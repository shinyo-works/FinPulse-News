"""釧路・北見・網走の3信金を専用抽出で集める（2026-12-09 本人決定 1a 2a 3a 4b）。

3信金とも信用金庫の共通サイト（shinkin.co.jp）にあり、汎用抽出では次の誤りが出た。
  北見: 日付と記事名が別の要素にあり、近くの最初の日付を全記事に当てる（7件すべて12/1）
  釧路: 一覧は部品ファイルから差し込まれ、部品の住所を基準にするとリンクが404になる
  網走: 「重要なお知らせ」タブにだけ載る記事を取りこぼし、メニューのリンクが混ざる
固定データは 2026-12-09 に取得した実ページを縮めたもの。
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import collect_and_send as collector

ROOT = Path(__file__).resolve().parents[1]

KITAMI_URL = "https://www.shinkin.co.jp/kitami/"
KITAMI_BACK_URL = "https://www.shinkin.co.jp/kitami/topics/backnumber.html"
KUSHIRO_URL = "https://www.shinkin.co.jp/kushiro/news.html"
KUSHIRO_FRAGMENT_URL = "https://www.shinkin.co.jp/kushiro/_news/history.html"
ABASHIRI_URL = "https://www.shinkin.co.jp/abashiri/_news/history.html"
ABASHIRI_IMPORTANT_URL = "https://www.shinkin.co.jp/abashiri/_news-1/history.html"

KITAMI_TOP_HTML = """<html><body>
<nav><a href="kojin/index.html">個人のお客さま 2026.12.1</a></nav>
<section id="top_whatsnew">
<h1><img alt="新着情報"><a href="topics/backnumber.html"><img alt="過去の情報はこちら"></a></h1>
<dt class="new">2026.12.1</dt>
<dd><a href="info/pdf/20261201nenmatsu-eigyo.pdf">キャッシュコーナー（ATM）年末・年始 営業時間のご案内</a></dd>
<hr/>
<dt class="new">2026.11.27</dt>
<dd><a href="disclosure/pdf/disclosure202611.pdf">上半期の概況を掲載致しました。</a></dd>
<dt class="new">2026.11.25</dt>
<dd><a href="info/20261125yokinrate.html">預金金利引き上げのお知らせ</a></dd>
<dt class="new">2026.11.20</dt>
<dd>リンクの無い行</dd>
</section></body></html>"""

KITAMI_BACK_HTML = """<html><body>
<h2 id="category_title">北見しんきんからのお知らせ</h2>
<dl class="togglelist border boldtitle w08em">
<dt>2026.11.25</dt>
<dd><a href="../info/20261125yokinrate.html">預金金利引き上げのお知らせ</a></dd>
<dt>2026.9.14</dt>
<dd><a href="../info/pdf/20260914nenkin-teiki-notice.pdf">年金優遇定期預金預入限度額拡大のお知らせ</a></dd>
<dt>2012.08.01</dt>
<dd><a href="../info/pdf/old.pdf">古いお知らせ</a></dd>
</dl></body></html>"""

KUSHIRO_FRAGMENT_HTML = """<!-- ここから新着情報一覧が代入されます。 -->
<div class="newsbox clearfix"><div class="pcsite">
<div class="data">2026-12-08</div>
<div class="ntxt"><a href="_news/contents/21368/rate20261208.pdf" target="_blank"><p>預金金利改定のお知らせ
<img alt="New" class="icon_new" src="img/news/new.gif"/></p></a></div>
</div></div>
<div class="newsbox clearfix"><div class="pcsite">
<div class="data">2026-10-15</div>
<div class="ntxt"><a href="_news/contents/21347/20261015.pdf"><p>特別金利定期預金「団らん」の発売について</p></a></div>
</div></div>
<div class="newsbox clearfix"><div class="pcsite"><div class="data">2026-10-01</div></div></div>
"""


def _abashiri_page(title, rows):
    return f"""<html><body>
<nav><ul><li><a href="/abashiri/houjin/">法人・事業主のお客さま</a></li></ul></nav>
<ul class="tab"><li><a href="../_news/history.html">お知らせ</a></li><li><a href="../_news-1/history.html">重要なお知らせ</a></li></ul>
<h1>{title}</h1>
<div class="content"><ul class="news-list">{rows}</ul></div>
</body></html>"""


def _abashiri_row(date, href, title):
    return f"""<li><div class="head"><div class="date">{date}</div></div>
<div class="txt"><a class="link-set" href="{href}">{title}</a></div></li>"""


ABASHIRI_NEWS_HTML = _abashiri_page("あばしりしんきんのお知らせ一覧", "".join([
    _abashiri_row("2026年12月08日", "contents/21391/yokinkinri202612.8.pdf", "預金金利の引き上げについて"),
    _abashiri_row("2026年11月30日", "/abashiri/about/disclosure.php", "「2026年9月期情報開示誌」を掲載いたしました"),
    _abashiri_row("2026年10月22日", "contents/21380/link.pdf", "当金庫ホームページに掲載している外部サイトへのリンクについて"),
]))
ABASHIRI_IMPORTANT_HTML = _abashiri_page("重要なお知らせ一覧", "".join([
    _abashiri_row("2026年12月01日", "contents/21363/2027.01.08-01.12.pdf", "ＡＴＭ等のオンラインサービス臨時休止のお知らせ"),
    # 同じ記事が「お知らせ」タブにも別の住所で載っている
    _abashiri_row("2026年10月22日", "contents/21381/link.pdf", "当金庫ホームページに掲載している外部サイトへのリンクについて"),
]))

MAINTENANCE_HTML = "<html><body>ただいまメンテナンス中です 2026年12月09日</body></html>"


def _rows(items):
    return [(item["date"], item["title"], item["url"]) for item in items]


def _repository_config():
    # 本番と同じく共通語を合成した形で読む（CLAUDE.md: config.json を直接読むときは normalize_config を通す）
    return collector.normalize_config(json.loads((ROOT / "config.json").read_text(encoding="utf-8")))


class KitamiNewsTest(unittest.TestCase):
    def test_pairs_each_date_with_its_own_article_and_merges_both_pages(self):
        items = collector.scrape_kitami_news(KITAMI_TOP_HTML, KITAMI_URL, KITAMI_BACK_HTML, KITAMI_BACK_URL)
        self.assertEqual(
            [
                ("2026-12-01", "キャッシュコーナー（ATM）年末・年始 営業時間のご案内",
                 "https://www.shinkin.co.jp/kitami/info/pdf/20261201nenmatsu-eigyo.pdf"),
                ("2026-11-27", "上半期の概況を掲載致しました。",
                 "https://www.shinkin.co.jp/kitami/disclosure/pdf/disclosure202611.pdf"),
                ("2026-11-25", "預金金利引き上げのお知らせ", "https://www.shinkin.co.jp/kitami/info/20261125yokinrate.html"),
                ("2026-09-14", "年金優遇定期預金預入限度額拡大のお知らせ",
                 "https://www.shinkin.co.jp/kitami/info/pdf/20260914nenkin-teiki-notice.pdf"),
                ("2012-08-01", "古いお知らせ", "https://www.shinkin.co.jp/kitami/info/pdf/old.pdf"),
            ],
            _rows(items),
        )

    def test_missing_sections_are_extraction_failures(self):
        with self.assertRaisesRegex(collector.ExtractionError, "新着情報欄"):
            collector.scrape_kitami_news(MAINTENANCE_HTML, KITAMI_URL, KITAMI_BACK_HTML, KITAMI_BACK_URL)
        with self.assertRaisesRegex(collector.ExtractionError, "過去の情報"):
            collector.scrape_kitami_news(KITAMI_TOP_HTML, KITAMI_URL, MAINTENANCE_HTML, KITAMI_BACK_URL)

    def test_reads_the_top_page_and_the_backnumber_page(self):
        pages = {KITAMI_URL: KITAMI_TOP_HTML, KITAMI_BACK_URL: KITAMI_BACK_HTML}
        with mock.patch.object(collector, "fetch_page", side_effect=lambda url, encoding=None: pages[url]) as fetch:
            items = collector.SCRAPERS["kitami_news"]({"name": "北見信用金庫"}, KITAMI_URL)
        self.assertEqual([KITAMI_URL, KITAMI_BACK_URL], [call.args[0] for call in fetch.call_args_list])
        self.assertEqual(5, len(items))


class KushiroNewsTest(unittest.TestCase):
    def test_links_are_resolved_from_the_display_page(self):
        items = collector.scrape_kushiro_news(KUSHIRO_FRAGMENT_HTML, KUSHIRO_URL)
        self.assertEqual(
            [
                ("2026-12-08", "預金金利改定のお知らせ",
                 "https://www.shinkin.co.jp/kushiro/_news/contents/21368/rate20261208.pdf"),
                ("2026-10-15", "特別金利定期預金「団らん」の発売について",
                 "https://www.shinkin.co.jp/kushiro/_news/contents/21347/20261015.pdf"),
            ],
            _rows(items),
        )
        # 部品ファイルの住所を基準にすると _news/_news/... になり 404（2026-12-09 確認）
        self.assertNotIn("/_news/_news/", " ".join(item["url"] for item in items))

    def test_reads_the_fragment_but_links_from_the_display_page(self):
        with mock.patch.object(collector, "fetch_page", return_value=KUSHIRO_FRAGMENT_HTML) as fetch:
            items = collector.SCRAPERS["kushiro_news"]({"name": "釧路信用金庫"}, KUSHIRO_URL)
        self.assertEqual(KUSHIRO_FRAGMENT_URL, fetch.call_args.args[0])
        self.assertTrue(items[0]["url"].startswith("https://www.shinkin.co.jp/kushiro/_news/contents/"))

    def test_missing_list_is_extraction_failure(self):
        with self.assertRaisesRegex(collector.ExtractionError, "釧路信用金庫"):
            collector.scrape_kushiro_news(MAINTENANCE_HTML, KUSHIRO_URL)


class AbashiriNewsTest(unittest.TestCase):
    PAGES = [(ABASHIRI_NEWS_HTML, ABASHIRI_URL), (ABASHIRI_IMPORTANT_HTML, ABASHIRI_IMPORTANT_URL)]

    def test_reads_both_tabs_without_menu_links_or_duplicates(self):
        items = collector.scrape_abashiri_news(self.PAGES)
        self.assertEqual(
            [
                ("2026-12-08", "預金金利の引き上げについて",
                 "https://www.shinkin.co.jp/abashiri/_news/contents/21391/yokinkinri202612.8.pdf"),
                ("2026-11-30", "「2026年9月期情報開示誌」を掲載いたしました",
                 "https://www.shinkin.co.jp/abashiri/about/disclosure.php"),
                ("2026-10-22", "当金庫ホームページに掲載している外部サイトへのリンクについて",
                 "https://www.shinkin.co.jp/abashiri/_news/contents/21380/link.pdf"),
                ("2026-12-01", "ＡＴＭ等のオンラインサービス臨時休止のお知らせ",
                 "https://www.shinkin.co.jp/abashiri/_news-1/contents/21363/2027.01.08-01.12.pdf"),
            ],
            _rows(items),
        )

    def test_reads_the_news_tab_and_the_important_tab_only(self):
        pages = {ABASHIRI_URL: ABASHIRI_NEWS_HTML, ABASHIRI_IMPORTANT_URL: ABASHIRI_IMPORTANT_HTML}
        with mock.patch.object(collector, "fetch_page", side_effect=lambda url, encoding=None: pages[url]) as fetch:
            collector.SCRAPERS["abashiri_news"]({"name": "網走信用金庫"}, ABASHIRI_URL)
        self.assertEqual([ABASHIRI_URL, ABASHIRI_IMPORTANT_URL], [call.args[0] for call in fetch.call_args_list])

    def test_extra_tab_without_the_list_keeps_the_news_tab(self):
        # 「重要なお知らせ」が空になって一覧の要素ごと消えても、お知らせタブの記事は捨てない（2026-12-20 のレビュー）
        items = collector.scrape_abashiri_news([(ABASHIRI_NEWS_HTML, ABASHIRI_URL), (MAINTENANCE_HTML, ABASHIRI_IMPORTANT_URL)])
        self.assertEqual(
            ["預金金利の引き上げについて", "「2026年9月期情報開示誌」を掲載いたしました",
             "当金庫ホームページに掲載している外部サイトへのリンクについて"],
            [item["title"] for item in items],
        )

    def test_news_tab_without_the_list_is_extraction_failure(self):
        with self.assertRaisesRegex(collector.ExtractionError, "_news/history"):
            collector.scrape_abashiri_news([(MAINTENANCE_HTML, ABASHIRI_URL), (ABASHIRI_IMPORTANT_HTML, ABASHIRI_IMPORTANT_URL)])

    def test_same_article_under_another_tab_url_stays_one_in_the_institution_index(self):
        # 週によって両タブのどちらの住所を拾っても、機関別の一覧では 1 件のまま（2026-12-20 のレビュー）
        def result(url):
            return collector.InstitutionResult(
                "網走信用金庫",
                [{"date": "2026-12-08", "title": "預金金利の引き上げについて", "url": url}],
                [],
                "プログラム",
            )
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory) / "output" / "data"
            collector.write_json_viewer_data(
                [result("https://www.shinkin.co.jp/abashiri/_news/contents/21391/a.pdf")], "2026-12-08", 30, data_dir=data_dir)
            collector.write_json_viewer_data(
                [result("https://www.shinkin.co.jp/abashiri/_news-1/contents/21392/a.pdf")], "2026-12-14", 30, data_dir=data_dir)
            index = json.loads((data_dir / "by-institution.json").read_text(encoding="utf-8"))
        items = index["institutions"][0]["items"]
        self.assertEqual(1, len(items))
        self.assertEqual(["2026-12-08", "2026-12-14"], sorted(items[0]["reports"]))
        # 新しい回の住所を案内する（ドメインの移転などで古い住所が開けなくなるため）
        self.assertEqual("https://www.shinkin.co.jp/abashiri/_news-1/contents/21392/a.pdf", items[0]["url"])

    def test_list_without_dates_is_extraction_failure(self):
        html = _abashiri_page("お知らせ", _abashiri_row("近日", "contents/1.pdf", "日付の無い記事"))
        with self.assertRaisesRegex(collector.ExtractionError, "日付"):
            collector.scrape_abashiri_news([(html, ABASHIRI_URL)])


class ShinkinConfigTest(unittest.TestCase):
    def setUp(self):
        self.config = _repository_config()
        self.by_name = {item["name"]: item for item in self.config["institutions"]}

    def judge(self, name, title, date="2026-11-30"):
        passed, excluded = collector.apply_filters(
            [{"date": date, "title": title, "url": "https://example.com/1"}],
            self.by_name[name],
            self.config["star_keywords"],
        )
        return "通過" if passed else f"除外（{excluded[0].get('exclude_keyword', '')}）"

    def test_shinkin_follow_obihiro_in_the_rate_table_order(self):
        names = [item["name"] for item in self.config["institutions"]]
        start = names.index("帯広信用金庫")
        self.assertEqual(
            ["帯広信用金庫", "釧路信用金庫", "北見信用金庫", "網走信用金庫", "北海道銀行"],
            names[start:start + 5],
        )
        self.assertEqual(
            ["kushiro_news", "kitami_news", "abashiri_news"],
            [self.by_name[name]["scraper"] for name in ("釧路信用金庫", "北見信用金庫", "網走信用金庫")],
        )

    def test_rate_and_fee_news_pass_in_all_four_shinkin(self):
        cases = [
            ("釧路信用金庫", "預金金利改定のお知らせ"),
            ("釧路信用金庫", "特別金利定期預金「団らん」の発売について"),
            ("釧路信用金庫", "信金ギャランティ株式会社の保証審査一時停止のお知らせ"),
            ("北見信用金庫", "短期プライムレートの引き上げについて（令和8年12月14日）"),
            ("北見信用金庫", "年金優遇定期預金預入限度額拡大のお知らせ"),
            ("網走信用金庫", "当金庫短期プライムレートの改定について"),
            # 帯広信金にも同じ通過語を当てる（本人指示 2026-12-09「帯広信金も載せる」）
            ("帯広信用金庫", "住宅ローン電子契約サービスの取扱開始について"),
        ]
        for name, title in cases:
            with self.subTest(name=name, title=title):
                self.assertEqual("通過", self.judge(name, title))

    def test_disclosure_publications_pass(self):
        # 決算・開示資料の掲載の知らせも載せる（本人決定 4b・帯広信金も同じ）
        for name, title in [
            ("網走信用金庫", "「2026年9月期情報開示誌」を掲載いたしました"),
            ("北見信用金庫", "上半期の概況を掲載致しました。"),
            ("北見信用金庫", "『2026年版　北見信用金庫の現況』を掲載いたしました。"),
            ("網走信用金庫", "網走信用金庫の現況「2026ディスクロージャー」を掲載いたしました"),
            ("帯広信用金庫", "2026年度半期ディスクロージャーを公開しました"),
        ]:
            with self.subTest(name=name, title=title):
                self.assertEqual("通過", self.judge(name, title))

    def test_genkyou_is_not_a_priority_word_for_other_institutions(self):
        # 「現況」は 4 信金の通過語だけ。共通の優先語にすると、他の機関の除外ルールを飛び越えた（2026-12-20 のレビュー）
        self.assertNotIn("現況", self.config["common_priority_keywords"])
        self.assertEqual("除外（障害）", self.judge("北海道銀行", "システム障害の現況について"))
        self.assertTrue(self.judge("JA木野", "年金受給者現況届の提出について").startswith("除外"))

    def test_unrelated_news_stays_excluded(self):
        cases = [
            ("網走信用金庫", "ＡＴＭ等のオンラインサービス臨時休止のお知らせ", "除外（休止）"),
            ("網走信用金庫", "当金庫になりすました不審なメールに注意願います", "除外（）"),
            ("北見信用金庫", "キャッシュコーナー（ATM）年末・年始 営業時間のご案内", "除外（）"),
            ("北見信用金庫", "「北見地区の景気動向調査」（2026年7月～9月期）を掲載しました。", "除外（）"),
            ("釧路信用金庫", "デコ活くしろ脱炭素セミナーの開催について", "除外（）"),
            ("釧路信用金庫", "釧路信用金庫「2027年カレンダー」の配布について", "除外（）"),
            ("釧路信用金庫", "偽アプリによるフィッシング詐欺にご注意ください", "除外（詐欺）"),
        ]
        for name, title, expected in cases:
            with self.subTest(name=name, title=title):
                self.assertEqual(expected, self.judge(name, title))


if __name__ == "__main__":
    unittest.main()
