import json
import re
import subprocess
import unittest
from pathlib import Path


class ViewerLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1] / "docs"
        cls.html = (root / "index.html").read_text(encoding="utf-8")
        cls.rate_html = (root / "rate-history.html").read_text(encoding="utf-8")
        cls.root_html = (root.parent / "index.html").read_text(encoding="utf-8")

    def test_site_title_lives_only_in_the_tab_row(self):
        # サイト名はタブ行の1か所だけ。検索窓の上とサイドバーには置かない。
        topbar = re.search(
            r'<header class="topbar">(.*?)</header>', self.html, re.DOTALL
        ).group(1)
        sidebar = re.search(
            r'<aside class="sidebar".*?</aside>', self.html, re.DOTALL
        ).group(0)

        self.assertNotIn("十勝金融機関News", topbar)
        self.assertNotIn("十勝金融機関News", sidebar)
        self.assertNotIn("brand-mark", self.html)
        self.assertNotIn("帯広エリア 金融機関レポート", self.html)
        self.assertEqual(1, self.html.count("十勝金融機関News</b>"))

    def test_rate_heading_moves_to_the_right_of_the_tabs(self):
        tabs = re.search(
            r'<nav class="product-tabs".*?</nav>', self.html, re.DOTALL
        ).group(0)

        self.assertLess(tabs.index('data-view="rate"'), tabs.index("金利履歴ビューアー"))
        self.assertIn("左が最新、右が過去です。", tabs)
        # 新着ニュース表示中はサイト名だけ、金利タブ表示中は説明だけを出す
        self.assertRegex(
            self.html,
            r'body\[data-view="news"\]\s*\.tab-note,\s*\n\s*body\[data-view="rate"\]\s*\.tab-note,'
            r'\s*\n\s*body\[data-view="car"\]\s*\.tab-note,'
            r'\s*\n\s*body\[data-view="features"\]\s*\.tab-note\s*\{[^}]*display:\s*flex;',
        )
        self.assertRegex(
            self.html,
            r'body\[data-view="news"\]\s*\.note-heading\s*\{\s*display:\s*none;\s*\}',
        )
        self.assertRegex(
            self.html,
            r'body\[data-view="rate"\]\s*\.tab-brand,\s*\n\s*body\[data-view="rate"\]\s*\.note-heading,'
            r'\s*\n\s*body\[data-view="car"\]\s*\.tab-brand,'
            r'\s*\n\s*body\[data-view="car"\]\s*\.note-heading,'
            r'\s*\n\s*body\[data-view="features"\]\s*\.tab-brand,'
            r'\s*\n\s*body\[data-view="features"\]\s*\.note-heading\s*\{\s*display:\s*none;\s*\}',
        )
        # 説明文はローン種別ごとに違うので、既定は非表示で表示中のタブのものだけ出す
        self.assertRegex(self.html, r"\.note-text\s*\{\s*display:\s*none;\s*\}")
        self.assertRegex(
            self.html,
            r'body\[data-view="rate"\]\s*\.note-rate,\s*\n\s*body\[data-view="car"\]\s*\.note-car,'
            r'\s*\n\s*body\[data-view="features"\]\s*\.note-features\s*\{\s*display:\s*inline;\s*\}',
        )
        # iframe 側の見出しは重複するので、埋め込み時だけ隠す
        self.assertRegex(
            self.rate_html,
            r"body\.embedded\s*\.site-header\s*\{[^}]*display:\s*none;",
        )
        self.assertIn('window.self !== window.top', self.rate_html)

    def test_site_name_leads_the_rate_tab_note(self):
        tabs = re.search(
            r'<nav class="product-tabs".*?</nav>', self.html, re.DOTALL
        ).group(0)

        # サイト名 → 金利履歴ビューアー → 説明文 の順
        self.assertLess(tabs.index("十勝金融機関News"), tabs.index("金利履歴ビューアー"))
        self.assertLess(tabs.index("金利履歴ビューアー"), tabs.index("左が最新"))
        # サイト名だけは縮めない（.tab-note b の flex を詳細度で上書きする）
        self.assertRegex(
            self.html,
            r"\.tab-note\s+\.tab-brand\s*\{[^}]*flex:\s*none;",
        )
        # 狭い画面ではサイト名と短い説明だけ残す
        self.assertRegex(
            self.html,
            r"\.tab-note\s+\.note-full,\s*\n\s*\.tab-note\s+\.note-heading\s*\{\s*display:\s*none;\s*\}",
        )

    def test_rate_tab_is_the_default_view(self):
        self.assertIn('<body data-mobile-pane="nav" data-view="rate">', self.html)
        tabs = re.search(
            r'<nav class="product-tabs".*?</nav>', self.html, re.DOTALL
        ).group(0)
        self.assertIn(
            '<button class="product-tab active" type="button" data-view="rate">住宅ローン金利情報</button>',
            tabs,
        )
        # URLが他のタブを指すときだけそちらへ切り替える。タブはニュースの読み込みを待たずに
        # 先に開く（通信待ちで金利タブが白紙にならず、途中で押したタブも引き戻さない）
        self.assertRegex(
            self.html,
            r'switchView\(parseHash\(INITIAL_HASH\)\?\.view \|\| "rate"\);\s*'
            r'initialize\(\)\.catch\(',
        )
        self.assertNotRegex(self.html, r"\.finally\(\(\) => \{\s*switchView\(")

    def test_car_loan_tab_shows_the_same_viewer_with_car_data(self):
        tabs = re.search(
            r'<nav class="product-tabs".*?</nav>', self.html, re.DOTALL
        ).group(0)
        self.assertIn(
            '<button class="product-tab" type="button" data-view="car">マイカーローン金利情報</button>',
            tabs,
        )
        # 住宅ローンの右隣に置く（新着ニュース → 住宅ローン → マイカーローン）
        self.assertLess(tabs.index('data-view="rate"'), tabs.index('data-view="car"'))
        # 同じビューアーを読むJSONだけ変えて使う
        self.assertIn('src: "./rate-history.html?dataset=car"', self.html)
        self.assertIn('<iframe id="carFrame" class="report-frame"', self.html)
        # ビューアー側は既知のデータセットだけを受け付ける
        self.assertIn('dataUrl: "./data/car-loan-history.json"', self.rate_html)
        self.assertIn('return Object.hasOwn(DATASETS, key ?? "") ? key : "housing";', self.rate_html)
        self.assertIn("const DATASET = DATASETS[DATASET_KEY];", self.rate_html)

    def test_guarantee_fee_is_stated_for_car_loans_only(self):
        """マイカーローンは表の上で保証料込を断り、商品ごとの扱いは「保証料」列に出す。"""
        datasets = re.search(
            r"const DATASETS = \{.*?\n    \};", self.rate_html, re.DOTALL
        ).group(0)
        car_block = datasets[datasets.index("car: {"):]
        housing_block = datasets[datasets.index("housing: {"):datasets.index("car: {")]
        # 住宅ローンは機関ごとに保証料の扱いが分かれるため凡例を出さない
        self.assertIn("guaranteeNote:", car_block)
        self.assertNotIn("guaranteeNote:", housing_block)
        self.assertIn("保証料込", car_block)
        # 取得不可の理由（例: 不正アクセスのため取得不可）は機関名セルの中で断る
        self.assertIn('<div class="outage-note">', self.rate_html)
        self.assertIn("escapeHtml(row.outage_note)", self.rate_html)
        self.assertIn(".outage-note {", self.rate_html)

    def test_guarantee_column_sits_right_of_the_rate_type(self):
        """2026-11-05 本人指示: 保証料は種別の右隣に表示する（住宅・マイカーとも）。"""
        head = re.search(r"const thead = `<tr>(.*?)</tr>`;", self.rate_html, re.DOTALL).group(1)
        self.assertLess(head.index('class="col-type">種別'), head.index('class="col-guarantee">保証料'))
        self.assertLess(head.index('class="col-guarantee">保証料'), head.index("columns.map"))
        row = re.search(r"return `<tr\$\{isBankStart.*?</tr>`;", self.rate_html, re.DOTALL).group(0)
        self.assertLess(row.index('class="col-type"'), row.index("${guaranteeCell}"))
        self.assertLess(row.index("${guaranteeCell}"), row.index('${cells.join("")}'))
        # 商品ごとに1つなので機関名と同じく結合する。機関名の下には保証料を出さない
        self.assertIn("guaranteeCell = guaranteeCellHtml(row, span);", self.rate_html)
        self.assertNotIn("guaranteeHtml", self.rate_html)
        # マイカーローンは行の区分（上流 banks.json 由来）、知らない値は橙に寄せる
        self.assertIn("row.guarantee_status", self.rate_html)
        self.assertIn('Object.hasOwn(GUARANTEE_LABELS, info.status) ? info.status : "unknown"', self.rate_html)
        self.assertIn('unknown: "記載なし"', self.rate_html)
        # 固定列にしない（狭い画面で金利の列を押し出さない）
        css = re.search(r"td\.col-guarantee \{[^}]*\}", self.rate_html).group(0)
        self.assertNotIn("sticky", css)

    def test_titles_use_the_japanese_site_name(self):
        # ブラウザのタブ名・ブックマーク名は画面上の見出しと同じ名前に揃える
        self.assertIn("<title>十勝金融機関News｜金利情報</title>", self.html)
        self.assertIn('const NEWS_TITLE = "十勝金融機関News｜新着ニュース";', self.html)
        self.assertIn('const RATE_TITLE = "十勝金融機関News｜金利情報";', self.html)
        self.assertIn('const CAR_TITLE = "十勝金融機関News｜マイカーローン金利情報";', self.html)
        self.assertIn("<title>十勝金融機関News｜金利情報</title>", self.rate_html)
        self.assertIn("<title>十勝金融機関News</title>", self.root_html)
        for html in (self.html, self.rate_html, self.root_html):
            self.assertNotIn("<title>FinPulse", html)

    def test_favicon_shows_a_bank_building(self):
        # 3ファイルとも同じ銀行アイコン（切妻＋3本柱＋台座）を使う
        for html in (self.html, self.rate_html, self.root_html):
            self.assertIn("M16 5 L28 12 H4 Z", html)
            self.assertEqual(3, html.count("width='3.4' height='9'"))

    def test_date_navigation_folds_old_reports(self):
        # 直近2か月はそのまま、それ以前は月ごと、前年度以前は会計年度ごとに畳む
        self.assertIn("const FLAT_MONTHS = 2;", self.html)
        self.assertRegex(
            self.html,
            r"function fiscalYear\(year, month\) \{\s*\n\s*return month < 4 \? year - 1 : year;",
        )
        self.assertIn("function groupReportDates(dates)", self.html)
        self.assertIn('`${fy}年度`', self.html)
        # 開閉は details なので JavaScript を足さずに動く
        self.assertIn('<details class="nav-group"', self.html)
        # 選択中の日付を含むグループは開いた状態で描く
        self.assertIn("dates.includes(selectedDate)", self.html)
        self.assertIn("allDates.includes(selectedDate)", self.html)
        # 畳んだ中の日付も同じクリック経路（data-date）を通る
        self.assertIn('data-date="${escapeHtml(date)}"', self.html)
        # 一覧は初期化時だけ作り、検索や選択のたびには作り直さない（開いた月が閉じないように）
        render_fn = re.search(r"function render\(\) \{.*?\n    \}", self.html, re.DOTALL).group(0)
        self.assertIn("syncNavigation();", render_fn)
        self.assertNotIn("renderNavigation();", render_fn)
        self.assertIn("function syncNavigation()", self.html)

    def test_panes_can_be_resized_and_the_width_persists(self):
        self.assertIn('id="paneResizer"', self.html)
        self.assertRegex(
            self.html,
            r"\.app-shell\s*\{[^}]*grid-template-columns:\s*var\(--sidebar-width\)",
        )
        self.assertRegex(self.html, r"\.pane-resizer\s*\{[^}]*cursor:\s*col-resize;")
        self.assertIn("localStorage.setItem(SIDEBAR_WIDTH_KEY", self.html)
        # モバイルは1画面1ペインなので調整バーを出さない
        self.assertRegex(self.html, r"\.pane-resizer\s*\{\s*display:\s*none;\s*\}")

    def test_collection_failures_remain_visible_during_filters(self):
        self.assertIn(
            'const FAILED_STATUSES = new Set(["fetch_failed", "parse_failed", "extract_failed"]);',
            self.html,
        )
        self.assertIn("function collectionFailureNotice(institution)", self.html)
        self.assertIn('role="status"><strong>収集に失敗しました</strong>', self.html)
        self.assertIn("escapeHtml(detail)", self.html)
        self.assertIn("&& !failureNotice) continue;", self.html)
        self.assertIn("収集失敗 ${failedCount}機関", self.html)

        functions = []
        for name in ("escapeHtml", "collectionFailureNotice"):
            match = re.search(
                rf"    function {name}\([^\n]*\) \{{[\s\S]*?\n    \}}",
                self.html,
            )
            self.assertIsNotNone(match, name)
            functions.append(match.group(0))
        script = (
            'const FAILED_STATUSES = new Set(["fetch_failed", "parse_failed", "extract_failed"]);\n'
            + "\n".join(functions)
            + """
            console.log(JSON.stringify({
              failed: collectionFailureNotice({ status: "fetch_failed", error: "<script>alert(1)</script>" }),
              empty: collectionFailureNotice({ status: "empty", error: "" }),
            }));
            """
        )
        result = subprocess.run(
            ["node", "-e", script],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        behavior = json.loads(result.stdout)
        self.assertIn("collection-error", behavior["failed"])
        self.assertIn("&lt;script&gt;", behavior["failed"])
        self.assertNotIn("<script>", behavior["failed"])
        self.assertEqual("", behavior["empty"])

    def test_institution_names_link_to_their_news_list(self):
        """機関名は by-institution.json の url（現在の設定）へリンクする。HTTP(S)以外は名前だけ。"""
        self.assertIn('<h2 class="section-title">${institutionNameHtml(institution.name)}</h2>', self.html)
        self.assertIn("elements.pageTitle.innerHTML = institutionNameHtml(state.selectedInstitution)", self.html)

        functions = []
        for name in ("escapeHtml", "safeUrl", "institutionListUrl", "institutionSourceNote", "institutionNameHtml"):
            match = re.search(
                rf"    function {name}\([^\n]*\) \{{[\s\S]*?\n    \}}",
                self.html,
            )
            self.assertIsNotNone(match, name)
            functions.append(match.group(0))
        script = (
            """
            const state = { institutionIndex: { institutions: [
              { name: "帯広信用金庫", url: "https://www.shinkin.co.jp/obishin/news/", items: [] },
              { name: "<b>罠</b>", url: "javascript:alert(1)", items: [] },
              { name: "URLなし", items: [] },
              { name: "みずほ銀行", url: "https://prtimes.jp/main/html/searchrlp/company_id/72026",
                source_note: "PR TIMES のみ<script>", items: [] },
              { name: "断り書きだけ", source_note: "取得元の注記", items: [] },
            ] } };
            """
            + "\n".join(functions)
            + """
            console.log(JSON.stringify({
              linked: institutionNameHtml("帯広信用金庫"),
              unsafe: institutionNameHtml("<b>罠</b>"),
              missing: institutionNameHtml("URLなし"),
              unknown: institutionNameHtml("未登録"),
              noted: institutionNameHtml("みずほ銀行"),
              noteOnly: institutionNameHtml("断り書きだけ"),
            }));
            """
        )
        result = subprocess.run(
            ["node", "-e", script],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        behavior = json.loads(result.stdout)
        self.assertIn('href="https://www.shinkin.co.jp/obishin/news/"', behavior["linked"])
        self.assertIn('target="_blank" rel="noopener noreferrer"', behavior["linked"])
        self.assertIn(">帯広信用金庫<", behavior["linked"])
        self.assertEqual("&lt;b&gt;罠&lt;/b&gt;", behavior["unsafe"])
        self.assertEqual("URLなし", behavior["missing"])
        self.assertEqual("未登録", behavior["unknown"])
        # 取得元の断り書き（2026-12-07 みずほ銀行）: リンクの後ろに出し、HTML は無害化、「公式サイト」とは言わない
        self.assertTrue(
            behavior["noted"].endswith('</a><span class="source-note">PR TIMES のみ&lt;script&gt;</span>')
        )
        self.assertIn('title="みずほ銀行のニュース一覧を新しいタブで開く"', behavior["noted"])
        self.assertNotIn("公式サイト", behavior["noted"])
        self.assertIn("ニュース一覧（公式サイト）", behavior["linked"])
        self.assertEqual('断り書きだけ<span class="source-note">取得元の注記</span>', behavior["noteOnly"])

    def test_url_names_accept_only_defined_views_and_datasets(self):
        """#constructor や ?dataset=__proto__ のような全オブジェクト共通の名前で壊れない。"""
        datasets = re.search(
            r"const DATASETS = \{.*?\n    \};", self.rate_html, re.DOTALL
        ).group(0)
        resolve = re.search(
            r"    function resolveDatasetKey\([^\n]*\) \{[\s\S]*?\n    \}", self.rate_html
        ).group(0)
        report_views = re.search(
            r"const REPORT_VIEWS = \{.*?\n    \};", self.html, re.DOTALL
        ).group(0)
        is_report_view = re.search(
            r"    function isReportView\([^\n]*\) \{[\s\S]*?\n    \}", self.html
        ).group(0)
        script = (
            'const RATE_TITLE = "r", CAR_TITLE = "c", FEATURES_TITLE = "f";\n'
            + datasets + "\n" + resolve + "\n" + report_views + "\n" + is_report_view
            + """
            const names = ["constructor", "__proto__", "toString", "hasOwnProperty", "", null, "unknown"];
            console.log(JSON.stringify({
              datasets: names.map(resolveDatasetKey),
              car: resolveDatasetKey("car"),
              views: names.map(isReportView),
              rate: isReportView("rate"),
            }));
            """
        )
        result = subprocess.run(
            ["node", "-e", script],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        behavior = json.loads(result.stdout)
        self.assertEqual(["housing"] * 7, behavior["datasets"])
        self.assertEqual("car", behavior["car"])
        self.assertEqual([False] * 7, behavior["views"])
        self.assertTrue(behavior["rate"])

    def test_missing_rates_are_not_collapsed_as_unchanged(self):
        function_names = (
            "isFiniteRate",
            "entryDate",
            "entryAt",
            "sameRate",
            "buildColumns",
        )
        functions = []
        for name in function_names:
            match = re.search(
                rf"    function {name}\([^\n]*\) \{{[\s\S]*?\n    \}}",
                self.rate_html,
            )
            self.assertIsNotNone(match, name)
            functions.append(match.group(0))

        script = "\n".join(functions) + """
        const dates = ["2026-08-15", "2026-08-08", "2026-08-01"];
        const numericRows = [{ history: dates.map((date) => ({ observed_on: date, rate: 1.25 })) }];
        const missingRows = [{ history: [{ observed_on: dates[0], rate: 1.25 }] }];
        console.log(JSON.stringify({
          equal: sameRate({ rate: 1.25 }, { rate: 1.25 }),
          oneMissing: sameRate({ rate: 1.25 }, undefined),
          bothMissing: sameRate(undefined, undefined),
          changed: sameRate({ rate: 1.25 }, { rate: 1.35 }),
          numericColumns: buildColumns(numericRows, dates).map((item) => item.kind),
          missingColumns: buildColumns(missingRows, dates).map((item) => item.kind),
        }));
        """
        result = subprocess.run(
            ["node", "-e", script],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        behavior = json.loads(result.stdout)

        self.assertTrue(behavior["equal"])
        self.assertFalse(behavior["oneMissing"])
        self.assertFalse(behavior["bothMissing"])
        self.assertFalse(behavior["changed"])
        self.assertEqual(["date", "nochange", "date"], behavior["numericColumns"])
        self.assertEqual(["date", "date", "date"], behavior["missingColumns"])


if __name__ == "__main__":
    unittest.main()
