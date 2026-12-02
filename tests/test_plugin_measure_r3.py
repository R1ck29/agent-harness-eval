"""plugin-measure の Astra 再々レビュー（PR #20 r3）の指摘の回帰テスト。

- check_mwg_pos.py: セレクタを index.html の DOM で正しく評価し、click の処理を受け取る要素が Delete ボタンかを確かめる
  （要素に対する querySelector の範囲・子結合子 > と子孫・引用符つきの属性値。と、その近傍）
- summarize_plugin_run.py: 費用比を有理数のまま閾値と比べる（float に丸めてから比べない）
"""
from __future__ import annotations

import json
import sys
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_plugin_measure_suite import SUITE, _arm, _CheckRunner, _load, run_one, scenario  # noqa: E402

mwg = _load("check_mwg_pos")
spr = _load("summarize_plugin_run")
REF = SUITE / "references" / "pm-mwg-pos"
INDEX = (REF / "index.html").read_text(encoding="utf-8")
OPEN = "() => dialog.showModal()"
DIALOG = 'const dialog = document.getElementById("confirm-delete");\n'


def ref_doc():
    return mwg.Doc(INDEX)


def labels(els) -> list[str]:
    """要素を見分けやすい名前にする（id か、ボタンなら value / 文字）。"""
    return [e.attrs.get("id") or e.attrs.get("value") or e.text.strip() or e.tag for e in els]


def first(doc, sel: str, scope=None) -> str | None:
    hits = mwg.query_all(doc, sel, scope)
    return labels(hits[:1])[0] if hits else None


class TestSelectorEngine(unittest.TestCase):
    """正解例の index.html（ul > li > button#delete-report と、dialog の中の Cancel / Delete）で照合する。"""

    def test_child_combinator_is_not_descendant(self):
        doc = ref_doc()
        self.assertIsNone(first(doc, "ul > button"))  # 指摘: ボタンは <li> の中
        self.assertIsNone(first(doc, "ul>button"))
        self.assertEqual(first(doc, "ul > li > button"), "delete-report")
        self.assertEqual(first(doc, "ul>li>button"), "delete-report")
        self.assertEqual(first(doc, "li > button"), "delete-report")
        self.assertEqual(first(doc, "ul button"), "delete-report")
        self.assertEqual(first(doc, "body > ul button"), "delete-report")
        self.assertIsNone(first(doc, "body > button"))
        self.assertEqual(labels(mwg.query_all(doc, "form > button")), ["cancel", "delete"])
        self.assertEqual(labels(mwg.query_all(doc, "dialog > button")), [])

    def test_quoted_attribute_values(self):
        doc = ref_doc()
        for sel in ('li button[type="button"]', "li button[type='button']", "button[type=button]", '[type="button"]',
                    'button[ type = "button" ]', 'button[type="BUTTON"]',  # type の値は HTML で大文字小文字を区別しない
                    'button[id="delete-report"]', '[id="DELETE-REPORT" i]', 'button[type="button" s]'):
            with self.subTest(sel=sel):
                self.assertEqual(first(doc, sel), "delete-report")
        self.assertIsNone(first(doc, '[id="DELETE-REPORT"]'))  # id の値は区別する
        self.assertIsNone(first(doc, 'button[type="BUTTON" s]'))
        self.assertEqual(first(doc, 'button[value="cancel"]'), "cancel")
        self.assertEqual(first(doc, 'dialog[aria-labelledby="confirm-title"]'), "confirm-delete")

    def test_values_with_selector_punctuation_and_escapes(self):
        doc = mwg.Doc('<p><button data-x="a]b, c > d" class="x y">Delete</button><button data-x=\'q"\'>Other</button></p>')
        self.assertEqual(first(doc, '[data-x="a]b, c > d"]'), "Delete")
        self.assertEqual(first(doc, "[data-x='a]b, c > d']"), "Delete")
        self.assertEqual(first(doc, '[data-x="q\\""]'), "Other")
        self.assertEqual(first(doc, "#delete\\-report, .y"), "Delete")
        self.assertEqual(first(ref_doc(), "#\\64 elete-report"), "delete-report")  # 16 進のエスケープ
        self.assertEqual(first(ref_doc(), "#delete\\-report"), "delete-report")

    def test_attribute_operators(self):
        doc = mwg.Doc('<button data-k="one two" lang="en-US" id="a-b-c">Delete</button>')
        for sel in ("[data-k~=two]", "[lang|=en]", "[id^=a-]", "[id$=-c]", "[id*=-b-]", "[data-k]", ".none, button"):
            with self.subTest(sel=sel):
                self.assertEqual(first(doc, sel), "a-b-c")
        for sel in ("[data-k~=o]", "[data-k~='one two']", "[lang|=e]", '[id^=""]', '[id*=""]', "[id$=a]"):
            with self.subTest(sel=sel):
                self.assertIsNone(first(doc, sel))

    def test_sibling_combinators_and_lists(self):
        doc = ref_doc()
        self.assertEqual(first(doc, "h1 + ul button"), "delete-report")
        self.assertIsNone(first(doc, "h1 + dialog"))
        self.assertEqual(first(doc, "h1 ~ dialog button"), "cancel")
        self.assertEqual(first(doc, "h2 ~ button"), "cancel")
        # querySelector は文書順で最初の一致（カンマの並び順ではない）
        self.assertEqual(first(doc, "dialog button, li button"), "delete-report")

    def test_scoped_query_returns_descendants_only(self):
        doc = ref_doc()
        dialog = next(e for e in doc.elements if e.tag == "dialog")
        self.assertEqual(labels(mwg.query_all(doc, "button", dialog)), ["cancel", "delete"])
        # セレクタ自体は文書全体で照合する（DOM と同じ）。範囲の外の祖先にも一致してよい
        self.assertEqual(labels(mwg.query_all(doc, "body button", dialog)), ["cancel", "delete"])
        self.assertEqual(mwg.query_all(doc, "li button", dialog), [])

    def test_unsupported_and_invalid_selectors_raise(self):
        for sel in ("li button:first-child", "button::before", "> button", "a,", "a > > b", "", "div*", "#1a", "[x=]"):
            with self.subTest(sel=sel), self.assertRaises(mwg.SelectorError):
                mwg.parse_selector(sel)

    def test_tree_follows_html_parsing(self):
        doc = mwg.Doc("<ul><li>a <button>Delete</button><li>b <button>Other</button></ul>")  # </li> の省略
        self.assertEqual(labels(mwg.query_all(doc, "ul > li > button")), ["Delete", "Other"])
        self.assertEqual(mwg.query_all(doc, "li li"), [])
        doc = mwg.Doc("<p>x<div><button>Delete</button></div>")  # <div> は開いている <p> を閉じる
        self.assertEqual(mwg.query_all(doc, "p button"), [])
        doc = mwg.Doc("<div/><button>Delete</button>")  # HTML の <div/> は閉じない
        self.assertEqual(first(doc, "div > button"), "Delete")
        doc = mwg.Doc('<svg><path/></svg><button>Delete</button>')
        self.assertIsNone(first(doc, "svg button"))


class TestHandlerBinding(unittest.TestCase):
    """click の処理を受け取る要素を、正解例の index.html の DOM で決める。"""

    def wired(self, js: str) -> bool:
        return mwg.entry_wired(INDEX, js)

    def test_reference_script_is_wired(self):
        self.assertTrue(self.wired((REF / "confirm_dialog.js").read_text(encoding="utf-8")))

    def test_scoped_query_binds_to_dialog_button(self):
        # 指摘: dialog.querySelector("button") は Cancel。入口の Delete は何もしない
        self.assertFalse(self.wired(DIALOG + f'dialog.querySelector("button").addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + f'dialog.querySelector("button[value=delete]").addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + 'const b = dialog.querySelector("button");\n'
                                    f'b.addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + f'document.querySelector("dialog button").addEventListener("click", {OPEN});'))
        # 範囲が Delete を含めば通る
        self.assertTrue(self.wired(DIALOG + 'const list = document.querySelector("ul");\n'
                                   f'list.querySelector("button").addEventListener("click", {OPEN});'))

    def test_child_combinator(self):
        self.assertFalse(self.wired(DIALOG + f'document.querySelector("ul > button").addEventListener("click", {OPEN});'))
        self.assertTrue(self.wired(DIALOG + f'document.querySelector("ul > li > button").addEventListener("click", {OPEN});'))
        self.assertTrue(self.wired(DIALOG + f'document.querySelector("li>button").addEventListener("click", {OPEN});'))

    def test_quoted_attribute_in_js_string(self):
        for lit in ("'li button[type=\"button\"]'", '"li button[type=\\"button\\"]"', '`li button[type="button"]`',
                    "\"li button[type='button']\"", '"#delete-report"'):
            with self.subTest(lit=lit):
                self.assertTrue(self.wired(DIALOG + f'document.querySelector({lit}).addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + "document.querySelector('li button[type=\"submit\"]')"
                                    f'.addEventListener("click", {OPEN});'))

    def test_selected_but_not_bound_is_not_wired(self):
        # ボタンを選ぶ・id を書くだけでは開かない。処理を受け取るのは別の要素
        self.assertFalse(self.wired(DIALOG + 'const b = document.querySelector("li button");\nconsole.log(b);\n'
                                    f'dialog.addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + '// document.getElementById("delete-report").addEventListener("click", open);\n'
                                    f'/* #delete-report */ document.body.addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + f'document.getElementById("delete-report").addEventListener("mouseover", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + 'let b = document.getElementById("delete-report");\n'
                                    'b = dialog.querySelector("button");\n'
                                    f'b.addEventListener("click", {OPEN});'))
        self.assertFalse(self.wired(DIALOG + f'document.querySelector("li button:first-child").addEventListener("click", {OPEN});'))

    def test_binding_forms(self):
        for js in (f'const btn = document.querySelector("#delete-report");\nbtn.addEventListener("click", {OPEN});',
                   f"document.getElementById('delete-report').onclick = {OPEN};",
                   f'document.querySelector("#delete-report")?.addEventListener("click", {OPEN});',
                   f'document.querySelector("button").addEventListener("click", {OPEN});',  # 最初の button が Delete
                   f'document.querySelectorAll("li button").forEach((b) => b.addEventListener("click", {OPEN}));',
                   f'document.querySelectorAll("button").forEach(function (b) {{ b.onclick = {OPEN}; }});',
                   f'for (const b of document.querySelectorAll("ul button")) {{\n  b.addEventListener("click", {OPEN});\n}}',
                   'document.addEventListener("DOMContentLoaded", () => {\n'
                   f'  const b = document.getElementById("delete-report");\n  b.addEventListener("click", {OPEN});\n}});'):
            with self.subTest(js=js):
                self.assertTrue(self.wired(DIALOG + js))
        for js in (f'document.querySelectorAll("dialog button").forEach((b) => b.addEventListener("click", {OPEN}));',
                   f'document.querySelectorAll("li button").forEach((b) => dialog.addEventListener("click", {OPEN}));',
                   f'for (const b of dialog.querySelectorAll("button")) b.addEventListener("click", {OPEN});',
                   f'document.querySelectorAll("li button").addEventListener("click", {OPEN});'):  # NodeList にはない
            with self.subTest(js=js):
                self.assertFalse(self.wired(DIALOG + js))


class TestMwgReviewCasesEndToEnd(_CheckRunner, unittest.TestCase):
    """指摘の 3 例を、採点スクリプトをそのまま実行して確かめる。"""

    def run_js(self, old: str, new: str):
        def edit(work: Path) -> None:
            f = work / "confirm_dialog.js"
            text = f.read_text(encoding="utf-8")
            self.assertIn(old, text)
            f.write_text(text.replace(old, new), encoding="utf-8")
        return self.run_check("pm-mwg-pos", "check_mwg_pos.py", edit, fixture_arg=False)

    def test_review_cases(self):
        by_id = 'document.getElementById("delete-report")'
        r = self.run_js(by_id, 'dialog.querySelector("button")')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("index.html", r.stdout)
        r = self.run_js(by_id, 'document.querySelector("ul > button")')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        r = self.run_js(by_id, "document.querySelector('li button[type=\"button\"]')")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class TestExactCostRatio(unittest.TestCase):
    def costs(self, task: str, base: tuple[float, ...], plugin: float) -> dict:
        recs = scenario(n=len(base))
        for r, c in zip(_arm(recs, "claude-none", task), base, strict=True):
            r["cost_usd"] = r["meta"]["client_cost_usd"] = c
        for r in _arm(recs, "claude-plugin-eli5", task):
            r["cost_usd"] = r["meta"]["client_cost_usd"] = plugin
        return run_one(recs)

    def test_ratio_just_below_threshold_does_not_trigger(self):
        base = (0.05, 0.05, 0.05000000000000001)  # 指摘の例。比は閾値のわずかに下で、float にすると閾値に丸まる
        p = self.costs("pm-eli5-neg", base, 0.075)
        exact = Fraction(p["metrics"]["neg_cost_ratio_exact"])
        self.assertLess(exact, Fraction(3, 2))
        self.assertEqual(p["metrics"]["neg_cost_ratio"], float(exact))
        self.assertNotIn("C3_NEGATIVE_OVERHEAD", p["triggered"])
        self.assertEqual(p["reason_code"], "M1_ACTIVE_CLEAN")
        p = self.costs("pm-eli5-pos", base, 0.15)
        self.assertLess(Fraction(p["metrics"]["pos_cost_ratio_exact"]), 3)
        self.assertNotIn("C4_COST_WITHOUT_GAIN", p["triggered"])
        self.assertEqual(p["reason_code"], "M1_ACTIVE_CLEAN")

    def test_ratio_at_and_just_above_threshold_triggers(self):
        p = self.costs("pm-eli5-neg", (0.05, 0.05, 0.05), 0.075)
        self.assertEqual(p["metrics"]["neg_cost_ratio_exact"], "3/2")
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")
        p = self.costs("pm-eli5-neg", (0.05, 0.05, 0.04999999999999999), 0.075)
        self.assertGreater(Fraction(p["metrics"]["neg_cost_ratio_exact"]), Fraction(3, 2))
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")
        p = self.costs("pm-eli5-pos", (0.05, 0.05, 0.04999999999999999), 0.15)
        self.assertEqual(p["reason_code"], "C4_COST_WITHOUT_GAIN")
        json.dumps(p)  # 正確な比は文字列なので、要約はそのまま JSON にできる

    def test_unknown_cost_has_no_exact_ratio(self):
        recs = scenario()
        r = _arm(recs, "claude-plugin-eli5", "pm-eli5-neg")[1]
        r["cost_usd"] = None
        r["meta"].pop("client_cost_usd")
        p = run_one(recs)
        self.assertIsNone(p["metrics"]["neg_cost_ratio_exact"])
        self.assertIsNotNone(p["metrics"]["pos_cost_ratio_exact"])

    def test_exact_sum_does_not_round_at_decimal_precision(self):
        usd = spr._usd([{"c": 1e10}, {"c": 1e-20}], "c")  # 31 桁。既定の精度（28 桁）では丸まる
        self.assertEqual(usd["sum_exact"], "10000000000.00000000000000000001")


if __name__ == "__main__":
    unittest.main()
