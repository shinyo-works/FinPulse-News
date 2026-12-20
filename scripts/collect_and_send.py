"""
scripts/collect_and_send.py — 金融機関新着情報収集・レポート送信
GitHub Actions で週次実行される

収集方式:
  - 標準サイト: BeautifulSoup（プログラム解析）
  - サイト固有の構造: SCRAPERS 登録簿の専用抽出（帯広信金・北洋XML・北海道銀行・JA帯広かわにし・JA木野・みずほ銀行の PR TIMES RSS）
  - Claude API 経路はコードのみ温存・凍結中（use_claude: true は設定検証で拒否する。
    再有効化の条件は CLAUDE.md の設計決定事項を参照）
"""
import os
import json
import time
import re
import calendar
import shutil
import sys
import tempfile
import threading
import unicodedata
import warnings
from dataclasses import dataclass
try:
    # XXE・billion-laughs 対策。本番(GitHub Actions)では defusedxml をインストール済み
    from defusedxml import ElementTree as ET
except ImportError:  # ローカルにdefusedxml未導入の場合のフォールバック
    import xml.etree.ElementTree as ET
    warnings.warn(
        "defusedxml が未導入のため標準XML解析へ縮退します。本番では必ずdefusedxmlを導入してください。",
        RuntimeWarning,
        stacklevel=2,
    )
from datetime import datetime, timedelta, timezone
from pathlib import Path
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
import anthropic

try:
    # requests の apparent_encoding と同じ判定実装（requestsの必須依存・lockでハッシュ固定済み）
    import charset_normalizer as _charset_detector
except ImportError:  # chardet 構成の requests 向けフォールバック
    import chardet as _charset_detector

try:
    from .emailer import send_resend_email
except ImportError:
    from emailer import send_resend_email

# 実行環境(GitHub Actions)はUTCで動くため、日付の基準は日本時間(JST)に固定する。
# 本命の起動は月曜08:05 JST（= 日曜23:05 UTC）なので、JST化しないとレポートが日曜日付になる。
JST = timezone(timedelta(hours=9))

# 機関別ヴューアー用の全期間集約は、この月数までに制限してサイズを頭打ちにする。
# 日付別レポートは対象外のため、過去分も従来どおりすべて閲覧できる。
INSTITUTION_WINDOW_MONTHS = 24
DEFAULT_STAR_KEYWORDS = ("金利", "キャンペーン")

# 除外ルールの照合先。既定は記事名。記事名では区別できない区分（JAおとふけの
# ホクレン給油所ニュースなど）だけ、URLを見て落とすために "url" を使う。
EXCLUDE_TARGET_TITLE = "title"
EXCLUDE_TARGET_URL = "url"
EXCLUDE_TARGETS = (EXCLUDE_TARGET_TITLE, EXCLUDE_TARGET_URL)
# 全機関共通の語の置き場（config.json の最上位）。normalize_config が各機関へ配る。
COMMON_KEYWORD_KEYS = (
    "common_include_keywords",
    "common_exclude_keywords",
    "common_priority_keywords",
)
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_XML_BYTES = 5 * 1024 * 1024
# 取得元の断り書き（画面とメールで機関名に添える）の上限。長いと見出しが崩れる
MAX_SOURCE_NOTE_CHARS = 60
# PR TIMES の企業ページ。会社ごとの RSS（companyrdf.php）はこの会社番号から作る
PRTIMES_COMPANY_PAGE_RE = re.compile(r"^https://prtimes\.jp/main/html/searchrlp/company_id/(\d{1,10})/?$")
REQUEST_TIMEOUT = (5, 30)  # 接続待ち・読取無通信の上限（秒）
# 1 回の応答を読み切るまでの上限（秒）。REQUEST_TIMEOUT は「無通信の時間」しか見ないため、
# 30 秒未満の間隔で少しずつ返し続けるサイトが 1 つあると、収集全体が 15 分の打ち切りに
# 当たってその週のメールと公開が無くなる（2026-10-07 監査 W9）。
MAX_RESPONSE_SECONDS = 60
MAX_PROGRAMMATIC_ITEMS = 60  # 汎用抽出が1ページから採る記事数の上限
VIEWER_READY_MARKER_NAME = "viewer-json-ready.txt"
FAILED_STATUSES = {"fetch_failed", "parse_failed", "extract_failed"}


class FetchError(RuntimeError):
    """外部ページを安全に取得できなかった。"""


class ExtractionError(RuntimeError):
    """取得ページから記事一覧を抽出できなかった。"""


@dataclass
class InstitutionResult:
    """1金融機関分の収集結果と、正常0件を区別できる状態。"""

    name: str
    passed: list
    excluded: list
    method: str
    status: str = "ok"
    error: str = ""
    url: str = ""  # 機関のニュース一覧ページ（レポートの機関名に添える）
    source_note: str = ""  # 取得元の断り書き（公式サイト以外から集める機関だけ。config の source_note）


def now_jst():
    """JST基準の現在時刻（tz-aware）"""
    return datetime.now(JST)


def viewer_ready_marker_path(data_dir="output/data"):
    """JSON三点セットの成功マーカーのパス。unlink側と作成側で同じ導出を使う。"""
    return Path(data_dir).parent / VIEWER_READY_MARKER_NAME


def validate_config(config):
    """config.json の必須項目・型・重複・収集方式を検証する。"""
    if not isinstance(config, dict):
        raise ValueError("config.json のルートはオブジェクトにしてください。")

    lookback_days = config.get("lookback_days", 30)
    if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days < 0:
        raise ValueError("lookback_days は0以上の整数にしてください。")

    star_keywords = config.get("star_keywords", list(DEFAULT_STAR_KEYWORDS))
    if not isinstance(star_keywords, list) or not all(
        isinstance(value, str) and value for value in star_keywords
    ):
        raise ValueError("star_keywords は空でない文字列の配列にしてください。")

    for key in COMMON_KEYWORD_KEYS:
        values = config.get(key, [])
        if not isinstance(values, list) or not all(
            isinstance(value, str) and value for value in values
        ):
            raise ValueError(f"{key} は空でない文字列の配列にしてください。")

    institutions = config.get("institutions")
    if not isinstance(institutions, list) or not institutions:
        raise ValueError("institutions は1件以上の配列にしてください。")

    seen_names = set()
    for index, institution in enumerate(institutions, start=1):
        if not isinstance(institution, dict):
            raise ValueError(f"institutions[{index}] はオブジェクトにしてください。")
        name = institution.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"institutions[{index}].name は空でない文字列にしてください。")
        if name in seen_names:
            raise ValueError(f"金融機関名が重複しています: {name}")
        seen_names.add(name)

        url = institution.get("url")
        parsed_url = urlparse(url) if isinstance(url, str) else None
        if not parsed_url or parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ValueError(f"{name} の url はHTTP(S)の絶対URLにしてください。")

        scraper = institution.get("scraper", "programmatic")
        if not isinstance(scraper, str) or scraper not in VALID_SCRAPERS:
            raise ValueError(f"{name} の scraper が未対応です: {scraper}")
        if scraper == "prtimes_rdf" and prtimes_company_id(url) is None:
            raise ValueError(
                f"{name} の url は PR TIMES の企業ページ"
                "（https://prtimes.jp/main/html/searchrlp/company_id/<数字>）にしてください。"
            )
        if not is_valid_source_note(institution.get("source_note", "")):
            raise ValueError(
                f"{name} の source_note は改行を含まない{MAX_SOURCE_NOTE_CHARS}文字以内の文字列にしてください。"
            )
        if not isinstance(institution.get("use_claude", False), bool):
            raise ValueError(f"{name} の use_claude は真偽値にしてください。")
        if institution.get("use_claude"):
            # 凍結中の経路は出力検証・期間判定・タイムアウトが未整備。設定1行で動かさない。
            raise ValueError(
                f"{name} の use_claude: true は指定できません。Claude抽出経路は凍結中です"
                "（再有効化の条件は CLAUDE.md の設計決定事項を参照）。"
            )

        include_keywords = institution.get("include_keywords", [])
        if not isinstance(include_keywords, list) or not all(
            isinstance(value, str) and value for value in include_keywords
        ):
            raise ValueError(f"{name} の include_keywords は文字列の配列にしてください。")

        exclude_rules = institution.get("exclude_rules", [])
        if not isinstance(exclude_rules, list):
            raise ValueError(f"{name} の exclude_rules は配列にしてください。")

        include_all = institution.get("include_all", False)
        if not isinstance(include_all, bool):
            raise ValueError(f"{name} の include_all は真偽値にしてください。")
        if include_all and (include_keywords or exclude_rules):
            # 全件通過の機関に語を書いても効かない。効かない設定を残すと、
            # 後から読んだ人が「この語で絞っている」と誤解するため拒否する。
            raise ValueError(
                f"{name} は include_all: true のため、include_keywords と exclude_rules は空にしてください。"
            )
        for rule_index, rule in enumerate(exclude_rules, start=1):
            if not isinstance(rule, dict) or not isinstance(rule.get("keyword"), str) or not rule["keyword"]:
                raise ValueError(f"{name} の exclude_rules[{rule_index}].keyword が不正です。")
            unless = rule.get("unless", [])
            if not isinstance(unless, list) or not all(
                isinstance(value, str) and value for value in unless
            ):
                raise ValueError(f"{name} の exclude_rules[{rule_index}].unless は文字列の配列にしてください。")
            if rule.get("target", EXCLUDE_TARGET_TITLE) not in EXCLUDE_TARGETS:
                raise ValueError(
                    f"{name} の exclude_rules[{rule_index}].target は "
                    f"{' / '.join(sorted(EXCLUDE_TARGETS))} のいずれかにしてください。"
                )


def normalize_config(config):
    """全機関共通の語を各機関へ合成する。apply_filters は合成後の値だけを読む。
    共通語を8機関へ手で複写していた頃、写し漏れで同種の記事が機関ごとに通ったり
    落ちたりした（HANDOFF 2026-08-31・JA木野）。
      - common_include_keywords → include_keywords の先頭（通過語）
      - common_exclude_keywords → common_exclude_keywords（機関の設定より先に除外）
      - common_priority_keywords → priority_keywords（機関ごとの除外より先に通過）"""
    common = config.get("common_include_keywords", [])
    common_exclude = list(config.get("common_exclude_keywords", []))
    common_priority = list(config.get("common_priority_keywords", []))
    for institution in config["institutions"]:
        own = institution.get("include_keywords", [])
        if institution.get("include_all"):
            # 全件通過の機関は語で判定しない。合成もしない（設定の見た目と挙動を一致させる）。
            institution["include_keywords"] = list(own)
            institution["common_exclude_keywords"] = []
            institution["priority_keywords"] = []
            continue
        institution["include_keywords"] = list(dict.fromkeys([*common, *own]))
        institution["common_exclude_keywords"] = list(common_exclude)
        institution["priority_keywords"] = list(common_priority)
    return config


def load_config():
    with open("config.json", encoding="utf-8") as f:
        config = json.load(f)
    validate_config(config)
    return normalize_config(config)


def read_limited_response(
    response, *, max_bytes, allowed_content_types, url, max_seconds=MAX_RESPONSE_SECONDS, clock=None
):
    """外部応答を上限付きで読み、想定外の種類・サイズ・読み取り時間を拒否する。"""
    clock = clock or time.monotonic
    deadline = clock() + max_seconds
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in allowed_content_types:
        raise FetchError(f"想定外のContent-Typeです ({content_type}): {url}")

    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            parsed_length = int(content_length)
            if parsed_length < 0:
                raise FetchError(f"Content-Length が不正です: {url}")
            if parsed_length > max_bytes:
                raise FetchError(f"応答サイズが上限を超えています: {url}")
        except ValueError:
            raise FetchError(f"Content-Length が不正です: {url}") from None

    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise FetchError(f"応答サイズが上限を超えています: {url}")
        if clock() > deadline:
            raise FetchError(f"応答の読み取りが {max_seconds} 秒を超えたため打ち切りました: {url}")
        chunks.append(chunk)
    return b"".join(chunks)


def decode_html(content, encoding=None):
    """取得したbytesを文字列へデコードする。
    優先順は config の encoding 指定 → 実体からの自動判定 → utf-8。
    HTTPヘッダ宣言より実体判定を優先するのは、従来の apparent_encoding 既定
    （北洋の cp932 文字化け回避の経緯）を維持するため。"""
    if not encoding:
        detected = _charset_detector.detect(content) or {}
        encoding = detected.get("encoding") or "utf-8"
    try:
        return str(content, encoding, errors="replace")
    except (LookupError, TypeError):
        return str(content, errors="replace")


def fetch_limited(url, *, headers, max_bytes, allowed_content_types, max_seconds=MAX_RESPONSE_SECONDS):
    """接続から読み切りまでを max_seconds 以内に終える取得。

    requests のタイムアウトは「無通信の時間」しか見ないうえ、本文は塊（最大 64KB）が
    そろうまで戻ってこない。29 秒ごとに 1 バイト送るサイトでは、読み取りの途中で時間を
    確かめる方法では止められない（2026-10-07 監査 W9 の再レビュー指摘）。そこで取得全体を
    別スレッドで動かし、締切を過ぎたら待つのをやめる。取り残したスレッドは daemon なので、
    処理の終了を妨げない（接続は相手が切るかプロセス終了で閉じる）。
    """
    outcome = {}

    def worker():
        try:
            with requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT, stream=True) as resp:
                outcome["content"] = read_limited_response(
                    resp,
                    max_bytes=max_bytes,
                    allowed_content_types=allowed_content_types,
                    url=url,
                    max_seconds=max_seconds,
                )
        except BaseException as exc:  # 呼び出し側へそのまま渡す
            outcome["error"] = exc

    thread = threading.Thread(target=worker, name="fetch-limited", daemon=True)
    thread.start()
    thread.join(max_seconds)
    if thread.is_alive():
        raise FetchError(f"取得が {max_seconds} 秒を超えたため打ち切りました: {url}")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["content"]


def fetch_page(url, encoding=None):
    """HTMLページを取得してデコードする"""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        content = fetch_limited(
            url,
            headers=headers,
            max_bytes=MAX_HTML_BYTES,
            allowed_content_types={"text/html", "application/xhtml+xml"},
        )
        return decode_html(content, encoding)
    except Exception as e:
        print(f"  取得失敗 ({url}): {e}")
        if isinstance(e, FetchError):
            raise
        raise FetchError(f"ページ取得に失敗しました: {url}") from e


# 実在しない日付候補（電話番号の誤認など）は破棄する。同じ値を何度も出力しないための記録。
_REJECTED_DATE_CANDIDATES = set()


def _log_rejected_date(candidate, source):
    """破棄した日付候補を、同一値につき1回だけログへ残す（黙殺防止）。"""
    if candidate not in _REJECTED_DATE_CANDIDATES:
        _REJECTED_DATE_CANDIDATES.add(candidate)
        print(f"  日付候補を破棄（実在しない日付）: {candidate}（{source}）")


def extract_date_from_text(text):
    """テキストから日付（YYYY-MM-DD）を抽出。実在する日付だけを返す。
    電話番号「0155-24-1234」等がパターンに一致しても、実在日でなければ破棄して
    次の候補を探す。不正日付を通すと下流のJSON検証（validate_optional_date）が
    レポート全体を失敗させるため、ここで止める。"""
    patterns = [
        r'(\d{4})[./\-](\d{1,2})[./\-](\d{1,2})',
        r'(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日',
    ]
    for pat in patterns:
        for m in re.finditer(pat, text):
            y, mo, d = m.group(1), m.group(2), m.group(3)
            candidate = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
            if parse_ymd(candidate):
                return candidate
            _log_rejected_date(candidate, "テキスト")
    return ""


def date_n_months_ago(n, base=None):
    """base（未指定ならJST今日）から n ヶ月前の同日を返す。
    月末日はその月の最終日にクランプ（例: 5/31 の3ヶ月前 → 2/28）。"""
    d = (base or now_jst().date())
    month = d.month - n
    year = d.year
    while month <= 0:
        month += 12
        year -= 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def parse_ymd(value):
    """YYYY-MM-DD形式の日付をdateへ変換し、不正値はNoneを返す。"""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def validate_optional_date(value, field_name):
    """空欄またはYYYY-MM-DDの実在日だけを許可する。"""
    if value in (None, ""):
        return
    if not isinstance(value, str) or parse_ymd(value) is None:
        raise ValueError(f"{field_name} は YYYY-MM-DD 形式にしてください: {value!r}")


def validate_required_date(value, field_name):
    """YYYY-MM-DDの実在日を必須とする。"""
    if not isinstance(value, str) or parse_ymd(value) is None:
        raise ValueError(f"{field_name} は必須の YYYY-MM-DD 形式です: {value!r}")


def validate_optional_http_url(value, field_name):
    """空欄またはHTTP(S)の絶対URLだけを許可する。"""
    if value in (None, ""):
        return
    if not isinstance(value, str):
        raise ValueError(f"{field_name} は文字列にしてください。")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{field_name} はHTTP(S)の絶対URLにしてください: {value!r}")


def validate_report_document(report, source="レポートJSON"):
    """日付別ニュースJSONの後方互換を保った最小スキーマ検証。"""
    if not isinstance(report, dict):
        raise ValueError(f"{source} のルートはオブジェクトにしてください。")
    if report.get("schema_version", 1) != 1:
        raise ValueError(f"{source} の schema_version は未対応です。")
    validate_required_date(report.get("date"), f"{source}.date")
    lookback_days = report.get("lookback_days")
    if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days < 0:
        raise ValueError(f"{source}.lookback_days は0以上の整数にしてください。")

    institutions = report.get("institutions")
    if not isinstance(institutions, list):
        raise ValueError(f"{source}.institutions は配列にしてください。")
    seen_names = set()
    for institution_index, institution in enumerate(institutions, start=1):
        prefix = f"{source}.institutions[{institution_index}]"
        if not isinstance(institution, dict):
            raise ValueError(f"{prefix} はオブジェクトにしてください。")
        name = institution.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"{prefix}.name は空でない文字列にしてください。")
        if name in seen_names:
            raise ValueError(f"{source} の金融機関名が重複しています: {name}")
        seen_names.add(name)
        if not isinstance(institution.get("method", ""), str):
            raise ValueError(f"{prefix}.method は文字列にしてください。")
        status = institution.get("status", "ok")
        if status not in {"ok", "empty", *FAILED_STATUSES}:
            raise ValueError(f"{prefix}.status が不正です: {status!r}")
        error = institution.get("error", "")
        if not isinstance(error, str):
            raise ValueError(f"{prefix}.error は文字列にしてください。")
        if status in FAILED_STATUSES and not error:
            raise ValueError(f"{prefix}.error は失敗時に必須です。")

        for list_name in ("passed", "excluded"):
            items = institution.get(list_name)
            if not isinstance(items, list):
                raise ValueError(f"{prefix}.{list_name} は配列にしてください。")
            for item_index, item in enumerate(items, start=1):
                item_prefix = f"{prefix}.{list_name}[{item_index}]"
                if not isinstance(item, dict):
                    raise ValueError(f"{item_prefix} はオブジェクトにしてください。")
                if not isinstance(item.get("title"), str) or not item["title"]:
                    raise ValueError(f"{item_prefix}.title は空でない文字列にしてください。")
                validate_optional_date(item.get("date"), f"{item_prefix}.date")
                if list_name == "passed":
                    validate_optional_http_url(item.get("url"), f"{item_prefix}.url")
                    for flag_name in ("star", "fallback", "date_inferred"):
                        if flag_name in item and not isinstance(item[flag_name], bool):
                            raise ValueError(f"{item_prefix}.{flag_name} は真偽値にしてください。")
                elif not isinstance(item.get("exclude_keyword", ""), str):
                    raise ValueError(f"{item_prefix}.exclude_keyword は文字列にしてください。")


def validate_manifest(manifest):
    """日付一覧JSONを検証する。"""
    if not isinstance(manifest, dict) or manifest.get("schema_version", 1) != 1:
        raise ValueError("index.json の形式またはschema_versionが不正です。")
    reports = manifest.get("reports")
    if not isinstance(reports, list) or len(reports) != len(set(reports)):
        raise ValueError("index.json の reports は重複のない配列にしてください。")
    for index, report_date in enumerate(reports, start=1):
        validate_required_date(report_date, f"index.json.reports[{index}]")
    if reports != sorted(reports, reverse=True):
        raise ValueError("index.json の reports は新しい日付順にしてください。")


def validate_institution_index(document):
    """機関別集約JSONの最低限の構造を検証する。"""
    if not isinstance(document, dict) or document.get("schema_version", 1) != 1:
        raise ValueError("by-institution.json の形式またはschema_versionが不正です。")
    institutions = document.get("institutions")
    if not isinstance(institutions, list):
        raise ValueError("by-institution.json の institutions は配列にしてください。")
    seen_names = set()
    for institution_index, institution in enumerate(institutions, start=1):
        prefix = f"by-institution.json.institutions[{institution_index}]"
        if not isinstance(institution, dict):
            raise ValueError(f"{prefix} はオブジェクトにしてください。")
        name = institution.get("name")
        if not isinstance(name, str) or not name or name in seen_names:
            raise ValueError(f"{prefix}.name が空または重複しています。")
        seen_names.add(name)
        validate_optional_http_url(institution.get("url"), f"{prefix}.url")
        if not is_valid_source_note(institution.get("source_note", "")):
            raise ValueError(f"{prefix}.source_note が不正です。")
        items = institution.get("items")
        if not isinstance(items, list):
            raise ValueError(f"{prefix}.items は配列にしてください。")
        for item_index, item in enumerate(items, start=1):
            item_prefix = f"{prefix}.items[{item_index}]"
            if not isinstance(item, dict) or not isinstance(item.get("title"), str) or not item["title"]:
                raise ValueError(f"{item_prefix} が不正です。")
            validate_optional_date(item.get("date"), f"{item_prefix}.date")
            validate_optional_http_url(item.get("url"), f"{item_prefix}.url")
            reports = item.get("reports")
            if (
                not isinstance(reports, list)
                or not reports
                or len(reports) != len(set(reports))
            ):
                raise ValueError(f"{item_prefix}.reports は重複のない1件以上の配列にしてください。")
            for report_index, report_date in enumerate(reports, start=1):
                validate_required_date(report_date, f"{item_prefix}.reports[{report_index}]")
            if reports != sorted(reports, reverse=True):
                raise ValueError(f"{item_prefix}.reports は新しい日付順にしてください。")


def is_recent_excluded(item, today):
    """除外項目が配信日から3ヶ月以内かを判定する。不明・不正な日付は残す。"""
    today_date = parse_ymd(today) or now_jst().date()
    item_date = parse_ymd(item.get("date", ""))
    return item_date is None or item_date >= date_n_months_ago(3, today_date)


def extract_date_from_url(url):
    """URL 内の YYYYMMDD パターンから日付を抽出（例: /detail/20260528_xxx.html）。
    記事IDなどの8桁数字を日付と誤認しないよう、実在日だけを返す。"""
    m = re.search(r'/(\d{8})[_/]', url)
    if m:
        d = m.group(1)
        candidate = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
        if parse_ymd(candidate):
            return candidate
        _log_rejected_date(candidate, url)
    return ""


# 「今月のローン金利」のように、日付がどこにも無い常設ページを表す相対表現。
# これらは常に当月時点の情報なので、無日付のまま素通りさせず現在月の日付を補う。
_CURRENT_MONTH_WORDS = ["今月", "当月", "本月"]


def infer_date_from_relative_text(title):
    """タイトルに「今月」等の相対表現があれば、現在月の初日(YYYY-MM-01)を補う。
    十勝信組「今月のローン金利」など、ページ本体にも日付が無い常設項目が
    日付空欄のまま lookback を素通りするのを防ぎ、当月の項目として正しく扱う。"""
    if any(w in title for w in _CURRENT_MONTH_WORDS):
        return now_jst().replace(day=1).strftime("%Y-%m-%d")
    return ""


# ナビゲーションや不要リンクのキーワード
_SKIP_WORDS = [
    "ホーム", "トップ", "サイトマップ", "お問い合わせ", "アクセス", "採用",
    "English", "プライバシー", "個人情報", "免責事項", "著作権", "ログイン",
    "会員登録", "資料請求", "店舗", "ATM", "もっと見る", "一覧へ", "詳しくはこちら",
]


def scrape_news_programmatic(html, base_url):
    """BeautifulSoupでニュース一覧を汎用的に抽出"""
    soup = BeautifulSoup(html, "html.parser")
    items = []
    seen_articles = set()

    for a in soup.find_all("a", href=True):
        title = a.get_text(strip=True)

        if not (8 <= len(title) <= 150):
            continue
        if any(w in title for w in _SKIP_WORDS):
            continue

        href = a["href"]
        if not href or href.startswith(("#", "javascript", "mailto", "tel")):
            continue

        url = urljoin(base_url, href)
        article_key = (title, url)
        if article_key in seen_articles:
            continue
        seen_articles.add(article_key)

        date = ""
        for candidate in [a, a.parent, a.parent.parent if a.parent else None]:
            if candidate:
                date = extract_date_from_text(candidate.get_text())
                if date:
                    break
        if not date:
            date = extract_date_from_url(url)
        date_inferred = False
        if not date:
            date = infer_date_from_relative_text(title)
            date_inferred = bool(date)

        items.append({"date": date, "title": title, "url": url, "date_inferred": date_inferred})
        if len(items) >= MAX_PROGRAMMATIC_ITEMS:
            break

    return items


def scrape_ja_obihirokawanisi(html, base_url):
    """JA帯広かわにしの金融ニュース一覧から記事名・日付・URLを個別に抽出する。"""
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select(".content_section.news_list li.news_content")
    if not rows:
        raise ExtractionError("JA帯広かわにしのニュース一覧が見つかりませんでした。")

    items = []
    for row in rows:
        link = row.find("a", href=True)
        title_element = row.select_one(".news_content__text")
        date_element = row.select_one(".news_content__date")
        if not link or not title_element:
            continue

        title = title_element.get_text(" ", strip=True)
        href = link.get("href", "").strip()
        if not title or not href or href.startswith(("#", "javascript", "mailto", "tel")):
            continue

        date_text = date_element.get_text(" ", strip=True) if date_element else ""
        date = extract_date_from_text(date_text) or extract_date_from_url(href)
        items.append({
            "date": date,
            "title": title,
            "url": urljoin(base_url, href),
            "date_inferred": False,
        })

    if not items:
        raise ExtractionError("JA帯広かわにしのニュース記事を抽出できませんでした。")
    if not any(item["date"] for item in items):
        raise ExtractionError("JA帯広かわにしのニュース記事から日付を抽出できませんでした。")
    return items


def scrape_obishin_news(html, base_url):
    """帯広信用金庫のお知らせ一覧から記事名・日付・URL・分類を個別に抽出する。
    1件は「日付・分類ラベル（リンク）／記事名（リンク）」の組。汎用抽出では分類ラベル
    「インターネットバンキング」まで日付付きの記事として拾い、メニューのリンクも毎週
    20件以上混ざっていた。分類は categories に入れ、優先語の照合だけに使う。"""
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("li[class^='cat-'] > dl")
    if not rows:
        raise ExtractionError("帯広信用金庫のお知らせ一覧が見つかりませんでした。")

    items = []
    for row in rows:
        head = row.find("dt")
        link = row.select_one("dd a[href]")
        if not head or not link:
            continue

        title = link.get_text(" ", strip=True)
        href = link.get("href", "").strip()
        if not title or not href or href.startswith(("#", "javascript", "mailto", "tel")):
            continue

        items.append({
            "date": extract_date_from_text(head.get_text(" ", strip=True)),
            "title": title,
            "url": urljoin(base_url, href),
            "date_inferred": False,
            "categories": [
                label.get_text(" ", strip=True)
                for label in head.select("a.cat")
                if label.get_text(strip=True)
            ],
        })

    if not items:
        raise ExtractionError("帯広信用金庫のお知らせ記事を抽出できませんでした。")
    if not any(item["date"] for item in items):
        raise ExtractionError("帯広信用金庫のお知らせ記事から日付を抽出できませんでした。")
    return items


def _shinkin_item(date_text, link, base_url):
    """信金サイト共通: 日付の文字列と記事リンクから1件を作る。使えないリンクは None。"""
    title = link.get_text(" ", strip=True)
    href = link.get("href", "").strip()
    if not title or not href or href.startswith(("#", "javascript", "mailto", "tel")):
        return None
    return {
        "date": extract_date_from_text(date_text),
        "title": title,
        "url": urljoin(base_url, href),
        "date_inferred": False,
    }


def _finish_shinkin_items(items, name):
    """重なった記事（同じ日付と記事名）を1件にし、記事・日付が1件も無ければ失敗にする。
    URL では比べない。網走信金は同じ記事を2つのタブに載せ、タブごとに別の住所で指す
    （「外部サイトへのリンクについて」が両方のタブにあった）。"""
    unique = []
    seen = set()
    for item in items:
        key = (item["date"], item["title"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    if not unique:
        raise ExtractionError(f"{name}のお知らせ記事を抽出できませんでした。")
    if not any(item["date"] for item in unique):
        raise ExtractionError(f"{name}のお知らせ記事から日付を抽出できませんでした。")
    return unique


# 北見信金の「過去の情報」ページ（トップページから見た住所）。トップの新着欄は最新7件だけで、
# それより古い記事はこちらにしか無い（2026-12-09 確認: 新着欄 10/19〜12/1・過去の情報 9/14 以前）。
KITAMI_BACKNUMBER_PATH = "topics/backnumber.html"


def _dt_dd_items(rows, base_url):
    """北見信金: <dt>日付</dt><dd><a>記事名</a></dd> の組を読む。"""
    items = []
    for head in rows:
        body = head.find_next_sibling(["dt", "dd"])
        link = body.find("a", href=True) if body is not None and body.name == "dd" else None
        if link is None:
            continue
        item = _shinkin_item(head.get_text(" ", strip=True), link, base_url)
        if item:
            items.append(item)
    return items


def scrape_kitami_news(top_html, top_url, backnumber_html, backnumber_url):
    """北見信用金庫のトップの新着欄と「過去の情報」から記事を抽出する。
    日付と記事名が別の要素（dt と dd）にあり、汎用抽出は近くにある最初の日付を全記事に
    当ててしまう（トップの7件がすべて12/1、過去の90件がすべて9/14になった）。"""
    top_rows = BeautifulSoup(top_html, "html.parser").select("#top_whatsnew dt")
    if not top_rows:
        raise ExtractionError("北見信用金庫のトップページに新着情報欄が見つかりませんでした。")
    back_rows = BeautifulSoup(backnumber_html, "html.parser").select("dl.togglelist > dt")
    if not back_rows:
        raise ExtractionError("北見信用金庫の過去の情報の一覧が見つかりませんでした。")
    items = _dt_dd_items(top_rows, top_url) + _dt_dd_items(back_rows, backnumber_url)
    return _finish_shinkin_items(items, "北見信用金庫")


# 釧路信金のお知らせ一覧（news.html）は、一覧の中身をこの部品ファイルから差し込んで表示する。
KUSHIRO_FRAGMENT_PATH = "_news/history.html"


def scrape_kushiro_news(fragment_html, page_url):
    """釧路信用金庫のお知らせ一覧の部品ファイルから記事を抽出する。
    部品の中のリンクは表示用ページ（news.html）から見た住所で書かれているため、page_url を
    基準に組み立てる。部品ファイルの住所を基準にすると開けないページ（404）を指す。"""
    boxes = BeautifulSoup(fragment_html, "html.parser").select("div.newsbox")
    if not boxes:
        raise ExtractionError("釧路信用金庫のお知らせ一覧が見つかりませんでした。")
    items = []
    for box in boxes:
        date_element = box.select_one(".data")
        link = box.select_one(".ntxt a[href]")
        if date_element is None or link is None:
            continue
        item = _shinkin_item(date_element.get_text(" ", strip=True), link, page_url)
        if item:
            items.append(item)
    return _finish_shinkin_items(items, "釧路信用金庫")


# 網走信金のお知らせはタブ別のページに分かれる。設定の url（「お知らせ」タブ）に加えて読むタブ。
# 「重要なお知らせ」にだけ載る記事（ATM の休止など）があるため両方を読む（2026-12-09 本人決定 3a）。
# 「取り組み」（セミナー・景況調査）と「ご注意ください」（詐欺の注意喚起）は読まない。
ABASHIRI_EXTRA_TAB_PATHS = ("../_news-1/history.html",)


def scrape_abashiri_news(pages):
    """網走信用金庫のタブ別のお知らせ一覧（(html, url) の並び）から記事を抽出する。
    汎用抽出ではタブやメニューのリンク（「法人・事業主のお客さま」など）が日付なしの
    記事として混ざった。
    一覧が必須なのは先頭（設定の url の「お知らせ」タブ）だけ。追加のタブ（「重要なお知らせ」）は
    載せる記事が無いと一覧の要素ごと出ないことがあるため、一覧が無ければ警告して 0 件として扱う
    （2026-12-20 のレビュー。追加のタブのせいでお知らせタブの記事まで捨てないため）。"""
    items = []
    for index, (html, url) in enumerate(pages):
        lists = BeautifulSoup(html, "html.parser").select("ul.news-list")
        if not lists:
            if index > 0:
                print(f"  警告: 網走信用金庫の追加のタブに一覧が見つからないため 0 件として扱います: {url}")
                continue
            raise ExtractionError(f"網走信用金庫のお知らせ一覧が見つかりませんでした: {url}")
        for row in (li for news_list in lists for li in news_list.find_all("li", recursive=False)):
            date_element = row.select_one(".date")
            link = row.select_one(".txt a[href]")
            if date_element is None or link is None:
                continue
            item = _shinkin_item(date_element.get_text(" ", strip=True), link, url)
            if item:
                items.append(item)
    return _finish_shinkin_items(items, "網走信用金庫")


# 北海道銀行トップページの「お知らせ」欄の「ALL」タブに並ぶ区分。
# お知らせ一覧（/info/）は同じ区分をタブで分けて載せており、ここから ALL と同じ範囲を読む。
# トップページの ALL は最新5件しか出ないため、週次の取りこぼしを避けて一覧側を使う。
# 「EB情報」タブは ALL に含まれないため対象外（2026-10-08 にトップページで確認）。
HOKKAIDOBANK_ALL_TABS = ("お知らせ", "ニュースリリース", "カーリング")
HOKKAIDOBANK_REQUIRED_TABS = ("お知らせ", "ニュースリリース")


def scrape_hokkaidobank_info(html, base_url):
    """北海道銀行のお知らせ一覧から、トップページの ALL と同じ区分の記事を抽出する。
    汎用抽出はメニューのリンクで上限60件を使い切り、2つ目のタブ（ニュースリリース）を
    1件も読めていなかった。記事名に日付と「個人のお客さま」も連結されていた。"""
    soup = BeautifulSoup(html, "html.parser")
    tab_labels = {
        tab.get("data-tab"): tab.get_text("", strip=True)
        for tab in soup.select(".js-tab[data-tab]")
    }
    missing = [label for label in HOKKAIDOBANK_REQUIRED_TABS if label not in tab_labels.values()]
    if missing:
        raise ExtractionError(f"北海道銀行のお知らせ一覧に必要なタブがありません: {'・'.join(missing)}")
    wanted_tabs = {number for number, label in tab_labels.items() if label in HOKKAIDOBANK_ALL_TABS}

    items = []
    seen = set()  # 同じ記事が複数のタブに載る場合に備える
    for area in soup.select(".js-tab-area[data-tab]"):
        if area.get("data-tab") not in wanted_tabs:
            continue
        for row in area.select("ul.p-news-list > li"):
            link = row.find("a", href=True)
            title_element = row.select_one(".news-lead")
            date_element = row.select_one(".news-date p:not(.category)")
            if not link or not title_element:
                continue

            title = title_element.get_text(" ", strip=True)
            href = link.get("href", "").strip()
            if not title or not href or href.startswith(("#", "javascript", "mailto", "tel")):
                continue

            url = urljoin(base_url, href)
            if (title, url) in seen:
                continue
            seen.add((title, url))
            date_text = date_element.get_text(" ", strip=True) if date_element else ""
            items.append({
                "date": extract_date_from_text(date_text),
                "title": title,
                "url": url,
                "date_inferred": False,
            })

    if not items:
        raise ExtractionError("北海道銀行のお知らせ記事を抽出できませんでした。")
    if not any(item["date"] for item in items):
        raise ExtractionError("北海道銀行のお知らせ記事から日付を抽出できませんでした。")
    return items


def scrape_ja_kino(html, base_url):
    """JA木野の新着情報一覧から記事名・日付・URLを個別に抽出する。
    記事1件が1リンクに日付・カテゴリ・記事名を並べる構造で、汎用抽出では
    「2026.08.10JAバンク/貯める貯金金利の引き上げについて」と連結されるため専用化する。"""
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select(".l-news-list ul.news > li")
    if not rows:
        raise ExtractionError("JA木野のニュース一覧が見つかりませんでした。")

    items = []
    for row in rows:
        link = row.find("a", href=True)
        title_element = row.select_one(".title")
        date_element = row.select_one(".meta .date")
        if not link or not title_element:
            continue

        title = title_element.get_text(" ", strip=True)
        href = link.get("href", "").strip()
        if not title or not href or href.startswith(("#", "javascript", "mailto", "tel")):
            continue

        # URL側の日付（jakino_info_20260824.pdf）はPDF自体の日付で、掲載日と
        # ずれることがあるため補完に使わない。掲載日はDOMの .date だけを正とする。
        date_text = date_element.get_text(" ", strip=True) if date_element else ""
        items.append({
            "date": extract_date_from_text(date_text),
            "title": title,
            "url": urljoin(base_url, href),
            "date_inferred": False,
        })

    if not items:
        raise ExtractionError("JA木野のニュース記事を抽出できませんでした。")
    if not any(item["date"] for item in items):
        raise ExtractionError("JA木野のニュース記事から日付を抽出できませんでした。")
    return items


def _is_new_year_feed_not_published(error, year, this_year):
    """年明けに今年分の {year}.xml がまだ置かれていない状態（HTTP 404）かを判定する。
    両年必須の厳格化（前年分の欠落や通信失敗を見逃さない）は保ち、例外は1月の今年分の
    404だけに絞る。2月以降も404なら URL 変更などの異常として失敗させる。"""
    response = getattr(error, "response", None)
    return (
        isinstance(error, requests.HTTPError)
        and response is not None
        and response.status_code == 404
        and year == this_year
        and now_jst().month == 1
    )


def scrape_hokuyo_xml(base_url):
    """北洋銀行: 新着情報は JS で年別XMLフィード（announcement/{year}.xml）から描画される。
    静的HTMLには記事タイトルが無いため、XMLを直接取得して解析する。
    年またぎの lookback に備えて今年と前年の2ファイルを取得する。"""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    items = []
    seen = set()  # 同一記事が複数カテゴリで重複登録されるため除去
    this_year = now_jst().year
    for year in (this_year, this_year - 1):
        xml_url = urljoin(base_url, f"{year}.xml")
        try:
            content = fetch_limited(
                xml_url,
                headers=headers,
                max_bytes=MAX_XML_BYTES,
                allowed_content_types={
                    "application/xml",
                    "application/rss+xml",
                    "text/xml",
                },
            )
            root = ET.fromstring(content)
        except Exception as e:
            if _is_new_year_feed_not_published(e, year, this_year):
                print(f"  今年分のXMLは未公開のため前年分だけで続行します（1月のみ許容）: {xml_url}")
                continue
            print(f"  XML取得失敗 ({xml_url}): {e}")
            if isinstance(e, FetchError):
                raise
            raise FetchError(f"北洋銀行のXMLを取得・解析できませんでした: {xml_url}") from e
        for art in root.findall("article"):
            title_el = art.find("title")
            if title_el is None:
                continue
            title = (title_el.text or "").strip()
            title = re.sub(r"\s*\(PDF[^)]*\)\s*$", "", title)  # 「 (PDF 2.4MB)」を除去
            if not title:
                continue
            href = title_el.get("href", "")
            url = urljoin(base_url, href) if href else ""
            date = extract_date_from_text(art.findtext("viewdate", ""))
            if not date:
                date = extract_date_from_url(url)
            key = (title, date)  # 同一告知が複数カテゴリ・別IDで登録されるため
            if key in seen:
                continue
            seen.add(key)
            items.append({"date": date, "title": title, "url": url})
    if not items:
        raise ExtractionError("北洋銀行のXMLからニュース記事を抽出できませんでした。")
    return items


def is_valid_source_note(note):
    """取得元の断り書きは、改行（CR・LF とも）を含まない MAX_SOURCE_NOTE_CHARS 文字以内の文字列。

    設定（validate_config）と公開 JSON（validate_institution_index）の両方がこの判定を使う。
    メールでは 1 行として差し込むので、どちらの改行も通さない。省略・空文字は「断り書きなし」で可。
    """
    return (
        isinstance(note, str)
        and len(note) <= MAX_SOURCE_NOTE_CHARS
        and "\n" not in note
        and "\r" not in note
    )


def prtimes_company_id(url):
    """PR TIMES の企業ページの URL から会社番号を返す。形が違えば None。"""
    # fullmatch: 末尾の改行つきの URL も企業ページとして通さない（re の $ は末尾の改行の前でも一致する）
    match = PRTIMES_COMPANY_PAGE_RE.fullmatch(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def _xml_local_name(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xml_child_text(element, local_name):
    for child in element:
        if _xml_local_name(child.tag) == local_name:
            return (child.text or "").strip()
    return ""


def _feed_item_date(raw):
    """RSS 1.0 の dc:date（ISO 8601）か RSS 2.0 の pubDate（RFC 822）を JST の YYYY-MM-DD にする。"""
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=JST)
    try:
        return parsed.astimezone(JST).strftime("%Y-%m-%d")
    except (OverflowError, ValueError):
        # 9999-12-31T23:59:59Z のような範囲の端の日付。機関全体を失敗にせず、この記事の日付だけ空欄にする
        return ""


def scrape_prtimes_rdf(company_page_url):
    """PR TIMES の会社別 RSS（companyrdf.php）からプレスリリースを読む。

    みずほ銀行は自社サイトが自動取得を 403 で拒否する（robots.txt も含む。手元と Actions の両方で
    確認 2026-12-07）。拒否をすり抜けず、PR TIMES が公式に配る会社別 RSS（robots.txt で許可）を使う。
    拾えるのはプレスリリースだけで、手数料・規定などのお知らせは含まれない（config の source_note で断る）。
    """
    company_id = prtimes_company_id(company_page_url)
    if company_id is None:
        raise ExtractionError("PR TIMES の企業ページの URL から会社番号を読めませんでした。")
    feed_url = f"https://prtimes.jp/companyrdf.php?company_id={company_id}"
    # 名乗りは他の取得先と同じ形のまま（2026-12-07 本人決定）。PR TIMES は robots.txt で巡回を許可し、
    # この RSS を公式に配っているので、拒否の回避には当たらない（CLAUDE.md のみずほ銀行の項）
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        content = fetch_limited(
            feed_url,
            headers=headers,
            max_bytes=MAX_XML_BYTES,
            allowed_content_types={
                "application/xml",
                "application/rdf+xml",
                "application/rss+xml",
                "text/xml",
            },
        )
        root = ET.fromstring(content)
    except Exception as e:
        print(f"  RSS取得失敗 ({feed_url}): {e}")
        if isinstance(e, FetchError):
            raise
        raise FetchError(f"PR TIMES の RSS を取得・解析できませんでした: {feed_url}") from e
    items = []
    seen = set()
    for element in root.iter():
        if _xml_local_name(element.tag) != "item":
            continue
        title = " ".join(_xml_child_text(element, "title").split())
        if not title:
            continue
        url = _xml_child_text(element, "link")
        date = _feed_item_date(_xml_child_text(element, "date") or _xml_child_text(element, "pubDate"))
        key = (title, url)
        if key in seen:
            continue
        seen.add(key)
        items.append({"date": date, "title": title, "url": url})
    if not items:
        raise ExtractionError("PR TIMES の RSS からプレスリリースを1件も読めませんでした。")
    # RSS は配信の予約順などで日付が前後する（9/29 が 9/18 の後ろに来た）。新しい順にそろえる
    items.sort(key=lambda item: item["date"], reverse=True)
    return items


def _scrape_prtimes_institution(institution, url):
    del institution
    return scrape_prtimes_rdf(url)


def _scrape_programmatic_institution(institution, url):
    html = fetch_page(url, encoding=institution.get("encoding"))
    items = scrape_news_programmatic(html, url)
    # 汎用抽出はメニュー等を含む8〜150字のリンクを全部拾うため、実在の一覧ページで0件に
    # なるのは空応答・ボット対策ページ・全面改装などの異常時に限られる。専用抽出と同じく
    # 失敗として扱う。ここで返す項目はタイトルが必ずあるので、sanitize_items で全件
    # 落ちて0件になる経路は無い。ナビのリンクだけ残る改装はこの判定では検知できない。
    if not items:
        raise ExtractionError("汎用抽出で記事リンクを1件も取得できませんでした。")
    return items


def _scrape_hokuyo_institution(institution, url):
    del institution
    return scrape_hokuyo_xml(url)


def _scrape_ja_obihirokawanisi_institution(institution, url):
    html = fetch_page(url, encoding=institution.get("encoding"))
    return scrape_ja_obihirokawanisi(html, url)


def _scrape_ja_kino_institution(institution, url):
    html = fetch_page(url, encoding=institution.get("encoding"))
    return scrape_ja_kino(html, url)


def _scrape_obishin_institution(institution, url):
    html = fetch_page(url, encoding=institution.get("encoding"))
    return scrape_obishin_news(html, url)


def _scrape_hokkaidobank_institution(institution, url):
    html = fetch_page(url, encoding=institution.get("encoding"))
    return scrape_hokkaidobank_info(html, url)


def _scrape_kitami_institution(institution, url):
    backnumber_url = urljoin(url, KITAMI_BACKNUMBER_PATH)
    encoding = institution.get("encoding")
    return scrape_kitami_news(
        fetch_page(url, encoding=encoding), url, fetch_page(backnumber_url, encoding=encoding), backnumber_url
    )


def _scrape_kushiro_institution(institution, url):
    html = fetch_page(urljoin(url, KUSHIRO_FRAGMENT_PATH), encoding=institution.get("encoding"))
    return scrape_kushiro_news(html, url)


def _scrape_abashiri_institution(institution, url):
    urls = [url, *(urljoin(url, path) for path in ABASHIRI_EXTRA_TAB_PATHS)]
    return scrape_abashiri_news([(fetch_page(page, encoding=institution.get("encoding")), page) for page in urls])


# スクレイパーの登録簿。設定検証（VALID_SCRAPERS）とディスパッチが自動で揃うよう、
# 新方式を追加する場合はこの辞書へ1エントリ足すだけにする。
SCRAPERS = {
    "programmatic": _scrape_programmatic_institution,
    "hokuyo_xml": _scrape_hokuyo_institution,
    "ja_obihirokawanisi": _scrape_ja_obihirokawanisi_institution,
    "ja_kino": _scrape_ja_kino_institution,
    "hokkaidobank_info": _scrape_hokkaidobank_institution,
    "obishin_news": _scrape_obishin_institution,
    "prtimes_rdf": _scrape_prtimes_institution,
    "kushiro_news": _scrape_kushiro_institution,
    "kitami_news": _scrape_kitami_institution,
    "abashiri_news": _scrape_abashiri_institution,
}
# レポートの「収集: 〇〇」に出す方式名。載っていない方式は「プログラム」
SCRAPER_METHOD_LABELS = {"hokuyo_xml": "XML", "prtimes_rdf": "RSS（PR TIMES）"}


def method_label(institution):
    """機関の収集方式名。週次の収集と backfill_json の補完が同じ判定を使う。"""
    if institution.get("use_claude"):
        return "Claude API"
    return SCRAPER_METHOD_LABELS.get(institution.get("scraper", "programmatic"), "プログラム")
VALID_SCRAPERS = set(SCRAPERS)


def sanitize_items(items, source_name):
    """収集直後の外部由来アイテムを検証し、不正なものは項目単位で落とす入口防御。
    1件の不正が下流のJSON検証（validate_report_document）でレポート全体を
    失敗させないため、URL・日付は不正部分だけ空欄化して項目自体は残す。
    凍結中のClaude経路には適用しない（再有効化時の一括堅牢化でここへ合流させる）。"""
    cleaned = []
    dropped = 0
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            dropped += 1
            continue
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            dropped += 1
            continue
        entry = dict(item)
        entry["title"] = title.strip()

        item_url = entry.get("url", "")
        if item_url:
            parsed = urlparse(item_url) if isinstance(item_url, str) else None
            if not parsed or parsed.scheme not in {"http", "https"} or not parsed.netloc:
                print(f"  不正なURLを空欄化: {item_url!r}（{source_name}）")
                entry["url"] = ""

        date = entry.get("date", "")
        if date and (not isinstance(date, str) or parse_ymd(date) is None):
            print(f"  不正な日付を空欄化: {date!r}（{source_name}）")
            entry["date"] = ""

        categories = entry.get("categories", [])
        if not isinstance(categories, list) or not all(isinstance(value, str) for value in categories):
            print(f"  不正な分類を空欄化: {categories!r}（{source_name}）")
            entry["categories"] = []

        cleaned.append(entry)
    if dropped:
        print(f"  不正な項目を除外: {dropped}件（{source_name}）")
    return cleaned


def extract_news_with_claude(client, name, url, html, lookback_days):
    """Claude APIでHTMLからニュース一覧を抽出（複雑サイト用）"""
    cutoff_note = f"過去{lookback_days}日以内の記事のみ抽出してください。" if lookback_days else "すべての記事を抽出してください。"
    today = now_jst().strftime("%Y-%m-%d")
    html_truncated = html[:15000]

    prompt = f"""以下は「{name}」（{url}）の新着情報ページのHTMLです。
今日の日付: {today}
{cutoff_note}

ニュース記事の一覧を抽出し、以下のJSON形式のみ返してください（説明文不要）。
記事が見つからない場合は空配列 [] を返してください。
URLは絶対URLに変換してください。

[
  {{"date": "YYYY-MM-DD", "title": "記事タイトル", "url": "https://..."}}
]

HTML:
{html_truncated}"""

    try:
        # Haiku 5.5 は思考が既定で走る。切らずに effort "low" で浅く使う（2026-10-17 本人の方針）。
        # 思考も max_tokens に入るので、Haiku 4.5 時代の 2000 から上げてある
        response = client.messages.create(
            model="claude-haiku-5-5",
            max_tokens=8000,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": prompt}],
        )
        # 応答の先頭は思考ブロックのことがあるので、本文（text）を種類で拾う
        if response.stop_reason in ("max_tokens", "refusal"):
            raise ExtractionError(f"Claudeの応答が完結しませんでした（stop_reason={response.stop_reason}）。")
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        match = re.search(r'\[.*\]', text, re.DOTALL)
        if match:
            return json.loads(match.group())
        return []
    except Exception as e:
        print(f"  Claude抽出失敗: {e}")
        raise ExtractionError("Claude APIで記事一覧を抽出できませんでした。") from e


def filter_by_lookback(items, lookback_days):
    """lookback_days日以内の記事のみ通過（0=全件）。
    日付が空・不正な項目はfail-openで残す（既存仕様・テストで固定）。"""
    if not lookback_days:
        return items
    cutoff = (now_jst() - timedelta(days=lookback_days)).date()
    return [
        item
        for item in items
        if (item_date := parse_ymd(item.get("date", ""))) is None or item_date >= cutoff
    ]


def get_fallback_item(passed_all, lookback_days):
    """期間内に通過記事がない場合、期間外で最も新しい通過記事を返す"""
    if not lookback_days:
        return None
    cutoff = (now_jst() - timedelta(days=lookback_days)).date()
    older = [
        item
        for item in passed_all
        if (item_date := parse_ymd(item.get("date", ""))) is not None and item_date < cutoff
    ]
    if not older:
        return None
    best = max(older, key=lambda x: x["date"])
    best = dict(best)
    best["fallback"] = True
    return best


def normalize_match_text(value):
    """キーワード照合用に表記ゆれをそろえる（NFKC）。
    サイトによっては見た目が同じ別の文字で書く。帯広信金の「とかちの⼈事部」は
    「⼈」が康熙部首（U+2F08）で、通常の「人」では一致しなかった（2026-10-08）。
    全角英数・全角かっこもここで半角へそろうため、語は普段どおりの表記で書けばよい。"""
    return unicodedata.normalize("NFKC", value or "")


def _first_keyword_in(keywords, text):
    """text に含まれる最初の語を、設定に書かれた表記のまま返す。"""
    for keyword in keywords:
        if normalize_match_text(keyword) in text:
            return keyword
    return None


def apply_filters(items, institution, star_keywords=None):
    """記事を通過・除外へ振り分ける。判定は上から順に1回だけ当てる。

      1. include_all の機関 …… 全件通過（JA帯広かわにし。金融専用の一覧ページのため）
      2. 共通の除外語 ………… 除外（金融と無関係な催し等。優先語より強い）
      3. 共通の優先語 ………… 日付のある記事だけ通過（機関ごとの除外ルールより強い）
      4. 機関ごとの除外ルール … 除外
      5. 通過語 ……………………… 含めば通過、含まなければ除外

    3 で日付を条件にするのは、汎用抽出がメニューの「インターネットバンキング」等の
    リンクも拾うため（メニューには日付が無く、記事には必ず日付がある）。3 だけは記事名に
    加えてサイトの分類（専用抽出が入れる categories）も見る。帯広信金の「インターネット
    バンキング」分類の記事は、記事名にその語が無いことが多いため。
    語の照合は normalize_match_text で表記ゆれをそろえてから行う。"""
    include_all = institution.get("include_all", False)
    include_kw = institution.get("include_keywords", [])
    exclude_rules = institution.get("exclude_rules", [])
    common_exclude_kw = institution.get("common_exclude_keywords", [])
    priority_kw = institution.get("priority_keywords", [])
    if star_keywords is None:
        star_keywords = DEFAULT_STAR_KEYWORDS
    passed = []
    excluded = []

    def mark_star(item, match_title):
        if _first_keyword_in(star_keywords, match_title):
            item["star"] = True

    for item in items:
        title = item.get("title", "")
        match_title = normalize_match_text(title)

        if include_all:
            mark_star(item, match_title)
            passed.append(item)
            continue

        excluded_by = _first_keyword_in(common_exclude_kw, match_title)
        if excluded_by:
            item["exclude_keyword"] = excluded_by
            excluded.append(item)
            continue

        priority_text = normalize_match_text(" ".join([title, *item.get("categories", [])]))
        if item.get("date") and _first_keyword_in(priority_kw, priority_text):
            mark_star(item, match_title)
            passed.append(item)
            continue

        for rule in exclude_rules:
            kw = rule["keyword"]
            # 照合先はルール単位。unless も同じ文字列に対して見て、1ルール内で
            # 判断材料が2か所に割れないようにする。URLは表記ゆれをそろえずそのまま見る。
            if rule.get("target") == EXCLUDE_TARGET_URL:
                haystack = item.get("url", "")
                found = kw in haystack
                saved = any(u in haystack for u in rule.get("unless", []))
            else:
                found = normalize_match_text(kw) in match_title
                saved = bool(_first_keyword_in(rule.get("unless", []), match_title))
            if found and not saved:
                excluded_by = kw
                break

        if excluded_by:
            item["exclude_keyword"] = excluded_by
            excluded.append(item)
            continue

        if not include_kw or _first_keyword_in(include_kw, match_title):
            mark_star(item, match_title)
            passed.append(item)
        else:
            excluded.append(item)

    return passed, excluded


def format_report(results, today, lookback_days):
    """Markdown形式のレポートを生成"""
    lines = [f"# 金融機関新着情報レポート — {today}", ""]
    total_passed = 0
    total_excluded = 0
    failed_count = 0

    # 通過セクション（全機関）
    for result in results:
        lines.append(f"## {result.name}　*（収集: {result.method}）*")
        lines.append("")
        if result.url:
            # メールは平文で送るため、Markdownのリンク記法ではなくURLをそのまま置く
            # （多くのメールソフトが自動でリンクにする）。見出し行は backfill の解析対象なので変えない。
            lines.append(f"ニュース一覧: {result.url}")
            lines.append("")
        if result.source_note:
            lines.append(f"取得元: {result.source_note}")
            lines.append("")
        if result.status in FAILED_STATUSES:
            failed_count += 1
            lines.append(f"> ⚠️ 収集失敗: {result.error or '原因を確認してください。'}")
            lines.append("")
        lines.append(f"### ✅ 通過（{len(result.passed)}件）")
        if result.passed:
            lines.append("| 日付 | タイトル | URL |")
            lines.append("|---|---|---|")
            for item in result.passed:
                star = f" {ANNOTATION_BY_FLAG['star']}" if item.get("star") else ""
                note = f" {ANNOTATION_BY_FLAG['fallback']}" if item.get("fallback") else ""
                if item.get("date_inferred"):
                    note += f" {ANNOTATION_BY_FLAG['date_inferred']}"
                lines.append(f"| {item.get('date','')} | {item['title']}{star}{note} | {item.get('url','')} |")
        else:
            lines.append("（該当なし）")
        lines.append("")
        lines.append("---")
        lines.append("")
        total_passed += len(result.passed)

    # 除外セクション（全機関まとめて末尾）
    lines.append("# 除外一覧")
    lines.append("")
    for result in results:
        excluded_recent = [it for it in result.excluded if is_recent_excluded(it, today)]
        total_excluded += len(excluded_recent)
        lines.append(f"## {result.name}　❌ 除外（{len(excluded_recent)}件）")
        if excluded_recent:
            lines.append("| 日付 | タイトル | 除外キーワード |")
            lines.append("|---|---|---|")
            for item in excluded_recent:
                lines.append(f"| {item.get('date','')} | {item['title']} | {item.get('exclude_keyword','')} |")
        lines.append("")

    period = f"過去{lookback_days}日" if lookback_days else "全件"
    lines.append(f"*収集日時: {today} / 対象期間: {period}*")
    lines.append(f"*合計: 通過 {total_passed}件 / 除外 {total_excluded}件 / 収集失敗 {failed_count}機関*")
    return "\n".join(lines)


# Markdown表示用の注記。JSONでは文字列ではなく真偽値のフラグとして保持する。
# 付与（format_report）と除去（clean_report_title）の唯一の対応表。
# 値を1文字でも変えると既存Markdown・by-institution.json の重複除去キーと
# ズレるため、参照の追加はよいが値は変更しないこと。
ANNOTATION_BY_FLAG = {
    "star": "⭐金利・キャンペーン",
    "fallback": "※1ヵ月超・最新",
    "date_inferred": "※当月分（日付はページに記載なし・当月初で補完）",
}
_TITLE_ANNOTATIONS = list(ANNOTATION_BY_FLAG.values())
_HOKKAIDOBANK_LEGACY_PREFIX = re.compile(r"^\d{4}\.\d{2}\.\d{2}(?:個人のお客さま|法人のお客さま)+")


def clean_report_title(title):
    """タイトルからMarkdown表示用の注記を取り除く。"""
    cleaned = title or ""
    for annotation in _TITLE_ANNOTATIONS:
        cleaned = cleaned.replace(annotation, "")
    # 初期の手動レポートでは「⭐金利」という短い注記も使っていた。
    cleaned = re.sub(r"⭐(?:金利(?:・キャンペーン)?|キャンペーン)", "", cleaned)
    # 北海道銀行を汎用抽出していた頃（〜2026-10-05）は、記事名の前に掲載日と対象区分が
    # 連結されていた（例「2026.09.14個人のお客さま法人のお客さま各種預金規定改定のお知らせ」）。
    # 専用抽出に切り替えた後の記事名とそろえ、機関別の重複除去で同じ記事を1件にまとめる。
    cleaned = _HOKKAIDOBANK_LEGACY_PREFIX.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def build_report_data(results, today, lookback_days):
    """収集結果から、ヴューアーで使う1レポート分のデータを組み立てる。"""
    institutions = []
    for result in results:
        passed_data = []
        for item in result.passed:
            passed_data.append({
                "date": item.get("date", ""),
                "title": clean_report_title(item.get("title", "")),
                "url": item.get("url", ""),
                "star": bool(item.get("star")),
                "fallback": bool(item.get("fallback")),
                "date_inferred": bool(item.get("date_inferred")),
            })

        excluded_data = []
        for item in result.excluded:
            if not is_recent_excluded(item, today):
                continue
            excluded_data.append({
                "date": item.get("date", ""),
                "title": clean_report_title(item.get("title", "")),
                "exclude_keyword": item.get("exclude_keyword", ""),
            })

        institutions.append({
            "name": result.name,
            "method": result.method,
            "status": result.status,
            "error": result.error,
            "passed": passed_data,
            "excluded": excluded_data,
        })

    return {
        "schema_version": 1,
        "date": today,
        "lookback_days": lookback_days,
        "institutions": institutions,
    }


def order_institutions(institutions, institution_order):
    """金融機関を設定順に並べ、設定にない機関は元の順で末尾に残す。"""
    order_by_name = {
        name: index
        for index, name in enumerate(institution_order or [])
    }
    fallback_index = len(order_by_name)
    return [
        institution
        for _, institution in sorted(
            enumerate(institutions),
            key=lambda pair: (
                order_by_name.get(pair[1].get("name", ""), fallback_index),
                pair[0],
            ),
        )
    ]


def list_report_dates(data_dir):
    """日付別JSONのファイル名から、新しい順の日付一覧を作る。"""
    data_path = Path(data_dir)
    dates = [
        path.stem
        for path in data_path.glob("*.json")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem)
    ]
    return sorted(dates, reverse=True)


def build_institution_index(
    data_dir,
    window_months=INSTITUTION_WINDOW_MONTHS,
    today=None,
    institution_order=None,
    institution_urls=None,
    institution_notes=None,
):
    """全日付のJSONを読み、通過記事を機関別に重複なくまとめる。
    window_months を指定すると、その月数より古いレポートを集約から除外する。
    institution_urls（機関名→ニュース一覧URL）を渡すと各機関に url を添える。
    URLは過去レポートではなく現在の config.json を正とする（一覧ページが移転したら新しい方へ案内する）。"""
    data_path = Path(data_dir)
    institutions = {}

    cutoff = ""
    if window_months:
        base = today or now_jst().strftime("%Y-%m-%d")
        try:
            base_date = datetime.strptime(base, "%Y-%m-%d").date()
        except ValueError:
            base_date = now_jst().date()
        cutoff = date_n_months_ago(window_months, base_date).strftime("%Y-%m-%d")

    for report_date in list_report_dates(data_path):
        if cutoff and report_date < cutoff:
            continue
        report_path = data_path / f"{report_date}.json"
        with report_path.open(encoding="utf-8") as file:
            report = json.load(file)
        validate_report_document(report, str(report_path))

        for institution in report.get("institutions", []):
            name = institution.get("name", "")
            if not name:
                continue
            items_by_key = institutions.setdefault(name, {})
            for item in institution.get("passed", []):
                title = clean_report_title(item.get("title", ""))
                url = item.get("url", "")
                key = (title, url)
                item_date = item.get("date", "")
                if key not in items_by_key and item_date and not item.get("date_inferred"):
                    # 同じ日付・同じ記事名で URL だけ違うものは同じ記事として 1 件にまとめる。
                    # 網走信金は同じ記事を 2 つのタブに別の住所で載せ、週によって拾う住所が変わりうる
                    # （2026-12-20 のレビュー）。日付が補完のものは日付が当てにならないので対象外。
                    # 実データでも、十勝信組のドメイン移転・JAめむろの同じ通知の PDF と Word 版がまとまった。
                    # レポートは新しい順に読むので、先に入った新しい回の URL が残る（移転後の住所を案内する）。
                    for existing_key, existing in items_by_key.items():
                        if (
                            existing["title"] == title
                            and existing["date"] == item_date
                            and not existing["date_inferred"]
                        ):
                            key = existing_key
                            break
                if key not in items_by_key:
                    items_by_key[key] = {
                        "date": item.get("date", ""),
                        "title": title,
                        "url": url,
                        "star": bool(item.get("star")),
                        "fallback": bool(item.get("fallback")),
                        "date_inferred": bool(item.get("date_inferred")),
                        "reports": [],
                    }
                aggregate = items_by_key[key]
                if item_date and item_date > aggregate["date"]:
                    aggregate["date"] = item_date
                aggregate["star"] = aggregate["star"] or bool(item.get("star"))
                aggregate["fallback"] = aggregate["fallback"] or bool(item.get("fallback"))
                aggregate["date_inferred"] = aggregate["date_inferred"] or bool(item.get("date_inferred"))
                if report_date not in aggregate["reports"]:
                    aggregate["reports"].append(report_date)

    result = []
    for name, items_by_key in institutions.items():
        items = list(items_by_key.values())
        for item in items:
            item["reports"].sort(reverse=True)
        items.sort(key=lambda item: (bool(item["date"]), item["date"]), reverse=True)
        entry = {"name": name}
        url = (institution_urls or {}).get(name)
        if url:
            entry["url"] = url
        note = (institution_notes or {}).get(name)
        if note:
            entry["source_note"] = note
        entry["items"] = items
        result.append(entry)

    return {
        "schema_version": 1,
        "institutions": order_institutions(result, institution_order),
    }


def write_json_viewer_data(
    results,
    today,
    lookback_days,
    data_dir="output/data",
    institution_order=None,
    institution_urls=None,
    institution_notes=None,
):
    """三点セットを一時領域で全検証し、成功後だけ正本へ反映する。"""
    data_path = Path(data_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    marker_path = viewer_ready_marker_path(data_dir)
    marker_path.unlink(missing_ok=True)

    report_data = build_report_data(results, today, lookback_days)
    report_data["institutions"] = order_institutions(
        report_data["institutions"],
        institution_order,
    )
    validate_report_document(report_data)

    with tempfile.TemporaryDirectory(
        dir=data_path.parent,
        prefix=".viewer-json-",
    ) as temporary_directory:
        staging_path = Path(temporary_directory)
        for source in data_path.glob("*.json"):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", source.stem):
                shutil.copy2(source, staging_path / source.name)

        staged_report_path = staging_path / f"{today}.json"
        staged_report_path.write_text(
            json.dumps(report_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        manifest = {
            "schema_version": 1,
            "reports": list_report_dates(staging_path),
        }
        validate_manifest(manifest)
        staged_manifest_path = staging_path / "index.json"
        staged_manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        institution_index = build_institution_index(
            staging_path,
            institution_order=institution_order,
            institution_urls=institution_urls,
            institution_notes=institution_notes,
        )
        validate_institution_index(institution_index)
        staged_institution_path = staging_path / "by-institution.json"
        staged_institution_path.write_text(
            json.dumps(institution_index, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 公開入口のindex.jsonは最後に置換する。
        replacements = [
            (staged_report_path, data_path / staged_report_path.name),
            (staged_institution_path, data_path / "by-institution.json"),
            (staged_manifest_path, data_path / "index.json"),
        ]
        originals = {
            target: target.read_bytes() if target.exists() else None
            for _, target in replacements
        }
        replaced = []
        try:
            for staged, target in replacements:
                os.replace(staged, target)
                replaced.append(target)
        except Exception:
            for target in reversed(replaced):
                original = originals[target]
                if original is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(original)
            raise

    marker_path.write_text(today + "\n", encoding="utf-8")


def send_email(subject, body, *, idempotency_key=None):
    """Resend APIでメールを送信"""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    to_addr = os.environ.get("REPORT_TO", "").strip()
    if not api_key or not to_addr:
        print("送信設定が不足しているため、メール送信をスキップします")
        return False
    return send_resend_email(
        subject,
        body,
        api_key=api_key,
        to_addr=to_addr,
        raise_on_error=True,
        idempotency_key=idempotency_key,
    )


def collect_institution(institution, lookback_days, star_keywords, claude_client=None):
    """1機関を収集し、正常0件と失敗を区別した結果を返す。"""
    name = institution["name"]
    url = institution["url"]
    use_claude = institution.get("use_claude", False)
    scraper = institution.get("scraper", "programmatic")
    method = method_label(institution)
    source_note = institution.get("source_note", "")
    print(f"\n--- {name}（{method}）")

    try:
        if use_claude:
            html = fetch_page(url, encoding=institution.get("encoding"))
            if claude_client is None:
                try:
                    claude_client = anthropic.Anthropic()
                except Exception as exc:
                    raise ExtractionError("Claude APIクライアントを初期化できませんでした。") from exc
            items = extract_news_with_claude(
                claude_client,
                name,
                url,
                html,
                lookback_days,
            )
            passed, excluded = apply_filters(items, institution, star_keywords)
        else:
            items = sanitize_items(SCRAPERS[scraper](institution, url), name)
            passed_all, excluded = apply_filters(items, institution, star_keywords)
            passed = filter_by_lookback(passed_all, lookback_days)
            if not passed:
                fallback = get_fallback_item(passed_all, lookback_days)
                if fallback:
                    passed = [fallback]
    except FetchError as exc:
        print(f"  収集失敗: {exc}")
        return InstitutionResult(
            name,
            [],
            [],
            method,
            status="fetch_failed",
            error="ページまたはXMLを取得できませんでした。",
            url=url,
            source_note=source_note,
        ), claude_client
    except ExtractionError as exc:
        print(f"  抽出失敗: {exc}")
        return InstitutionResult(
            name,
            [],
            [],
            method,
            status="extract_failed",
            error="記事一覧を抽出できませんでした。",
            url=url,
            source_note=source_note,
        ), claude_client
    except Exception as exc:
        print(f"  解析失敗 ({name}): {type(exc).__name__}: {exc}")
        return InstitutionResult(
            name,
            [],
            [],
            method,
            status="parse_failed",
            error="取得内容を解析できませんでした。",
            url=url,
            source_note=source_note,
        ), claude_client

    status = "empty" if not items else "ok"
    print(f"  取得: {len(items)}件")
    print(f"  通過: {len(passed)}件 / 除外: {len(excluded)}件")
    return (
        InstitutionResult(name, passed, excluded, method, status=status, url=url, source_note=source_note),
        claude_client,
    )


def institution_source_notes(config):
    """機関名→取得元の断り書き（ある機関だけ）。URL と同じく現在の config.json を正とする。"""
    return {
        institution["name"]: institution["source_note"]
        for institution in config.get("institutions", [])
        if institution.get("source_note")
    }


def institution_list_urls(config):
    """機関名→ニュース一覧URL。収集先の url をそのまま使う（人が開く一覧ページと同じ）。"""
    return {
        institution["name"]: institution["url"]
        for institution in config.get("institutions", [])
    }


def run_collection(config, today):
    """収集から保存・送信まで実行し、Actionsへ返す終了コードを返す。"""
    lookback_days = config.get("lookback_days", 30)
    star_keywords = config.get("star_keywords", DEFAULT_STAR_KEYWORDS)
    institution_order = [
        institution["name"]
        for institution in config.get("institutions", [])
    ]
    institution_urls = institution_list_urls(config)
    institution_notes = institution_source_notes(config)

    print(f"=== 金融機関新着情報収集 ({today} / 過去{lookback_days}日) ===")
    viewer_ready_marker_path().unlink(missing_ok=True)

    claude_client = None  # use_claude機関がある時だけ遅延生成（現configでは未使用）
    results = []

    for institution in config["institutions"]:
        result, claude_client = collect_institution(
            institution,
            lookback_days,
            star_keywords,
            claude_client,
        )
        results.append(result)

    report = format_report(results, today, lookback_days)
    output_path = Path("output") / f"{today}.md"
    output_path.parent.mkdir(exist_ok=True)
    output_path.write_text(report, encoding="utf-8")
    print(f"\nレポート保存: {output_path}")

    # JSONはヴューアー用の追加出力。失敗してもメール送信とMarkdown保存は続ける。
    viewer_json_ok = False
    try:
        write_json_viewer_data(
            results,
            today,
            lookback_days,
            institution_order=institution_order,
            institution_urls=institution_urls,
            institution_notes=institution_notes,
        )
        viewer_json_ok = True
        print("ヴューアー用JSON保存: output/data/")
    except Exception as e:
        print(f"ヴューアー用JSON保存失敗（メール送信には影響しません）: {e}")

    failed_results = [result for result in results if result.status in FAILED_STATUSES]
    total_passed = sum(len(result.passed) for result in results)
    failure_note = f" / 失敗 {len(failed_results)}機関" if failed_results else ""
    subject = f"【金融機関新着情報】{today}（通過 {total_passed}件{failure_note}）"
    print(f"送信中: {subject}")
    email_ok = False
    try:
        email_ok = send_email(
            subject,
            report,
            idempotency_key=f"finpulse-news/{today}",
        )
    except Exception as exc:
        print(f"メール送信処理失敗: {type(exc).__name__}")

    issues = []
    if failed_results:
        issues.append(f"収集失敗 {len(failed_results)}機関")
    if not viewer_json_ok:
        issues.append("ヴューアーJSON生成失敗")
    if not email_ok:
        issues.append("メール送信失敗")
    if issues:
        print("\n処理は一部失敗しました: " + " / ".join(issues))
        print("生成済み成果物は保存済みです。")
        return 1

    print("\n完了！")
    return 0


def main():
    today = now_jst().strftime("%Y-%m-%d")
    config = load_config()
    return run_collection(config, today)


if __name__ == "__main__":
    sys.exit(main())
