"""みずほ銀行を PR TIMES の会社別 RSS から集める（2026-12-07 本人決定）。

みずほ銀行の自社サイトは自動取得を 403 で拒否する（robots.txt も含む・手元と Actions で確認）。
すり抜けず、PR TIMES が公式に配る RSS を読む。拾えるのはプレスリリースだけなので、
画面とメールに取得元の断り書き（source_note）を出す。
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import collect_and_send as collector
from tests.test_collect_and_send import FakeResponse, minimal_config

ROOT = Path(__file__).resolve().parents[1]
COMPANY_PAGE = "https://prtimes.jp/main/html/searchrlp/company_id/72026"

RDF = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel><title>株式会社みずほ銀行【プレスリリース】 by PR TIMES</title></channel>
  <item rdf:about="https://prtimes.jp/main/html/rd/p/000000001.000072026.html">
    <title>みずほ銀行、定期預金キャンペーンを開始</title>
    <link>https://prtimes.jp/main/html/rd/p/000000001.000072026.html</link>
    <dc:date>2026-09-18T09:00:02+09:00</dc:date>
  </item>
  <item rdf:about="https://prtimes.jp/main/html/rd/p/000000001.000072026.html">
    <title>みずほ銀行、定期預金キャンペーンを開始</title>
    <link>https://prtimes.jp/main/html/rd/p/000000001.000072026.html</link>
    <dc:date>2026-09-18T09:00:02+09:00</dc:date>
  </item>
  <item rdf:about="https://prtimes.jp/main/html/rd/p/000000002.000072026.html">
    <title>  深夜に出た
      リリース  </title>
    <link>https://prtimes.jp/main/html/rd/p/000000002.000072026.html</link>
    <dc:date>2026-11-30T15:30:00Z</dc:date>
  </item>
</rdf:RDF>""".encode("utf-8")

EMPTY_RDF = b'<?xml version="1.0"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"></rdf:RDF>'


def _response(content, content_type="application/xml"):
    return FakeResponse([content], content_type=content_type)


def _mizuho_config():
    # 本番と同じく共通語を合成した形で読む（CLAUDE.md: config.json を直接読むときは normalize_config を通す）
    return collector.normalize_config(json.loads((ROOT / "config.json").read_text(encoding="utf-8")))


class PrtimesRdfTest(unittest.TestCase):
    def test_reads_items_from_the_company_feed(self):
        with mock.patch.object(collector.requests, "get", return_value=_response(RDF)) as request:
            items = collector.scrape_prtimes_rdf(COMPANY_PAGE)
        # 会社ページの番号から RSS の URL を作る（設定の URL を取得先にそのまま使わない）
        self.assertEqual("https://prtimes.jp/companyrdf.php?company_id=72026", request.call_args.args[0])
        self.assertEqual(collector.REQUEST_TIMEOUT, request.call_args.kwargs["timeout"])
        # 重複は 1 件に、題名の改行・空白は詰める、日付は JST（UTC 15:30 は翌日）、新しい順
        self.assertEqual(
            [
                ("2026-12-01", "深夜に出た リリース"),
                ("2026-09-18", "みずほ銀行、定期預金キャンペーンを開始"),
            ],
            [(item["date"], item["title"]) for item in items],
        )
        self.assertTrue(all(item["url"].startswith("https://prtimes.jp/") for item in items))

    def test_items_are_sorted_newest_first(self):
        shuffled = RDF.replace(b"2026-11-30T15:30:00Z", b"2026-09-01T10:00:00+09:00")
        with mock.patch.object(collector.requests, "get", return_value=_response(shuffled)):
            items = collector.scrape_prtimes_rdf(COMPANY_PAGE)
        self.assertEqual(["2026-09-18", "2026-09-01"], [item["date"] for item in items])

    def test_out_of_range_date_blanks_only_that_item(self):
        # 範囲の端の日付 1 件で機関全体が parse_failed にならない（その記事の日付だけ空欄）
        self.assertEqual("", collector._feed_item_date("9999-12-31T23:59:59Z"))
        mixed = RDF.replace(b"2026-11-30T15:30:00Z", b"9999-12-31T23:59:59Z")
        with mock.patch.object(collector.requests, "get", return_value=_response(mixed)):
            items = collector.scrape_prtimes_rdf(COMPANY_PAGE)
        self.assertEqual(
            [("2026-09-18", "みずほ銀行、定期預金キャンペーンを開始"), ("", "深夜に出た リリース")],
            [(item["date"], item["title"]) for item in items],
        )

    def test_rss2_pubdate_is_also_understood(self):
        # RSS 2.0 でも UTC の夕方は JST の翌日（RSS 1.0 側は test_reads_items_from_the_company_feed）
        self.assertEqual("2026-12-01", collector._feed_item_date("Mon, 30 Nov 2026 15:00:00 GMT"))
        self.assertEqual("2026-11-30", collector._feed_item_date("Mon, 30 Nov 2026 14:59:59 GMT"))
        self.assertEqual("", collector._feed_item_date("日付ではない"))

    def test_empty_feed_is_an_extraction_failure(self):
        with mock.patch.object(collector.requests, "get", return_value=_response(EMPTY_RDF)), \
                self.assertRaisesRegex(collector.ExtractionError, "PR TIMES"):
            collector.scrape_prtimes_rdf(COMPANY_PAGE)

    def test_html_instead_of_xml_is_a_fetch_failure(self):
        with mock.patch.object(collector.requests, "get", return_value=_response(b"<html></html>", "text/html")), \
                self.assertRaises(collector.FetchError):
            collector.scrape_prtimes_rdf(COMPANY_PAGE)

    def test_company_id_is_read_only_from_the_company_page(self):
        self.assertEqual("72026", collector.prtimes_company_id(COMPANY_PAGE))
        self.assertEqual("72026", collector.prtimes_company_id(COMPANY_PAGE + "/"))
        for url in (
            "http://prtimes.jp/main/html/searchrlp/company_id/72026",
            "https://evil.example/main/html/searchrlp/company_id/72026",
            "https://prtimes.jp/companyrdf.php?company_id=72026",
            "https://prtimes.jp/main/html/searchrlp/company_id/abc",
            COMPANY_PAGE + "\n",
            COMPANY_PAGE + "/\n",
        ):
            with self.subTest(url=url):
                self.assertIsNone(collector.prtimes_company_id(url))


class PrtimesConfigTest(unittest.TestCase):
    def test_prtimes_scraper_requires_a_company_page_url(self):
        config = minimal_config()
        config["institutions"][0].update(scraper="prtimes_rdf", url="https://prtimes.jp/companyrdf.php?company_id=1")
        with self.assertRaisesRegex(ValueError, "PR TIMES の企業ページ"):
            collector.validate_config(config)

    def test_source_note_must_be_short_and_single_line(self):
        for bad in (
            "あ" * (collector.MAX_SOURCE_NOTE_CHARS + 1),
            "一行目\n二行目",
            "一行目\r二行目",
            "一行目\r\n二行目",
            1,
        ):
            config = minimal_config()
            config["institutions"][0]["source_note"] = bad
            with self.subTest(note=bad), self.assertRaisesRegex(ValueError, "source_note"):
                collector.validate_config(config)

    def test_repository_config_has_mizuho_after_hokuyo_with_a_note(self):
        config = _mizuho_config()
        collector.validate_config(config)
        names = [item["name"] for item in config["institutions"]]
        self.assertEqual(names.index("北洋銀行") + 1, names.index("みずほ銀行"))
        mizuho = config["institutions"][names.index("みずほ銀行")]
        self.assertEqual("prtimes_rdf", mizuho["scraper"])
        self.assertEqual(COMPANY_PAGE, mizuho["url"])
        self.assertIn("PR TIMES", mizuho["source_note"])
        # みずほ銀行の自社サイトは取得先にしない（403 で拒否される）
        self.assertNotIn("mizuhobank.co.jp", json.dumps(mizuho, ensure_ascii=False))


class SourceNoteOutputTest(unittest.TestCase):
    NOTE = "PR TIMES のプレスリリースのみ"

    def _result(self):
        return collector.InstitutionResult(
            "みずほ銀行",
            [{"date": "2026-09-18", "title": "定期預金キャンペーン", "url": "https://prtimes.jp/a"}],
            [],
            "RSS（PR TIMES）",
            url=COMPANY_PAGE,
            source_note=self.NOTE,
        )

    def test_mail_report_shows_the_note_under_the_list_link(self):
        report = collector.format_report([self._result()], "2026-12-14", 90)
        self.assertIn(f"ニュース一覧: {COMPANY_PAGE}\n\n取得元: {self.NOTE}\n", report)
        self.assertIn("## みずほ銀行　*（収集: RSS（PR TIMES））*", report)

    def test_heading_with_nested_parentheses_is_still_parsed_by_backfill(self):
        from scripts import backfill_json

        report = collector.format_report([self._result()], "2026-12-14", 90)
        heading = next(line for line in report.splitlines() if line.startswith("## みずほ銀行"))
        self.assertEqual(
            ("みずほ銀行", "RSS（PR TIMES）"), backfill_json.PASSED_HEADING_PATTERN.match(heading).groups()
        )

    def test_backfill_fills_the_method_from_the_same_rule(self):
        # 見出しに方式が無い古いレポートでも、みずほは本体と同じ「RSS（PR TIMES）」で復元される。
        # backfill の main() は本物の output/ を書き換えるので呼ばない（一時フォルダの Markdown だけで確かめる）
        from scripts import backfill_json

        methods = backfill_json.method_by_name_from_config(_mizuho_config())
        self.assertEqual("RSS（PR TIMES）", methods["みずほ銀行"])
        self.assertEqual("XML", methods["北洋銀行"])
        self.assertEqual("プログラム", methods["十勝信用組合"])
        frozen = {"institutions": [{"name": "凍結", "use_claude": True, "scraper": "hokuyo_xml"}]}
        self.assertEqual("Claude API", backfill_json.method_by_name_from_config(frozen)["凍結"])

        report = (
            "# 週次レポート\n\n## みずほ銀行\n\n### ✅ 通過（1件）\n"
            "| 日付 | タイトル | URL |\n|---|---|---|\n"
            "| 2026-09-18 | 定期預金キャンペーン | https://prtimes.jp/a |\n\n"
            "## 北洋銀行　*（収集: プログラム）*\n\n### ✅ 通過（0件）\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "2026-12-14.md"
            path.write_text(report, encoding="utf-8")
            parsed = backfill_json.parse_report(path, methods)
        by_name = {item["name"]: item["method"] for item in parsed["institutions"]}
        # 方式なし → 設定から補う。方式あり → 見出しの原文を優先する
        self.assertEqual({"みずほ銀行": "RSS（PR TIMES）", "北洋銀行": "プログラム"}, by_name)

    def test_note_reaches_institution_index_but_not_the_daily_json(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory) / "output" / "data"
            collector.write_json_viewer_data(
                [self._result()],
                "2026-12-14",
                90,
                data_dir=data_dir,
                institution_order=["みずほ銀行"],
                institution_urls={"みずほ銀行": COMPANY_PAGE},
                institution_notes={"みずほ銀行": self.NOTE},
            )
            index = json.loads((data_dir / "by-institution.json").read_text(encoding="utf-8"))
            daily = json.loads((data_dir / "2026-12-14.json").read_text(encoding="utf-8"))
        self.assertEqual(self.NOTE, index["institutions"][0]["source_note"])
        self.assertNotIn("source_note", daily["institutions"][0])

    def test_collect_institution_carries_the_note_and_method(self):
        institution = {
            "name": "みずほ銀行",
            "url": COMPANY_PAGE,
            "scraper": "prtimes_rdf",
            "source_note": self.NOTE,
            "include_keywords": ["預金"],
            "exclude_rules": [],
        }
        with mock.patch.object(collector.requests, "get", return_value=_response(RDF)):
            result, _ = collector.collect_institution(institution, 3650, ["キャンペーン"])
        self.assertEqual(self.NOTE, result.source_note)
        self.assertEqual("RSS（PR TIMES）", result.method)
        with mock.patch.object(collector.requests, "get", side_effect=collector.requests.Timeout("x")):
            failed, _ = collector.collect_institution(institution, 3650, ["キャンペーン"])
        self.assertEqual("fetch_failed", failed.status)
        self.assertEqual(self.NOTE, failed.source_note)

    def test_index_rejects_a_long_or_multiline_note(self):
        # 設定と公開 JSON は同じ判定（is_valid_source_note）を使う
        for bad in ("あ" * 61, "一行目\n二行目", "一行目\r二行目", "一行目\r\n二行目"):
            document = {"schema_version": 1, "institutions": [
                {"name": "みずほ銀行", "source_note": bad, "items": []},
            ]}
            with self.subTest(note=bad), self.assertRaisesRegex(ValueError, "source_note"):
                collector.validate_institution_index(document)

    def test_missing_or_empty_note_is_allowed_everywhere(self):
        for institution in (
            {"name": "テスト銀行", "items": []},
            {"name": "テスト銀行", "source_note": "", "items": []},
        ):
            with self.subTest(institution=institution):
                collector.validate_institution_index({"schema_version": 1, "institutions": [institution]})
        config = minimal_config()
        config["institutions"][0]["source_note"] = ""
        collector.validate_config(config)

    def test_only_institutions_with_a_note_are_listed(self):
        notes = collector.institution_source_notes(_mizuho_config())
        self.assertEqual(["みずほ銀行"], list(notes))


# ヴューアーでの見え方は test_viewer_layout.test_institution_names_link_to_their_news_list で実際に動かして確かめる


if __name__ == "__main__":
    unittest.main()
