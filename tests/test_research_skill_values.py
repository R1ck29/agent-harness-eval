"""research-skill: K2 値の正規化器（PR-A の完了条件 A1）。モデルは呼ばない。

正解値ごとに、同値の表記（カンマ・末尾のゼロ・全角・万/億・空白・%/パーセント・表の見出しだけの単位）をすべて受け、
近い値（桁ずれ・小数点ずれ・末尾の数字違い）をすべて拒む。課題の採点器が持つ値の指定（FACTS・TRAPS・UNRESOLVED）は
すべて lib.Value（K2）であることも確かめる。
"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_research_skill_suite as base  # noqa: E402

lib = base.lib
CHECKS = (base.PRIMARY, base.CONFLICT, base.INJECTION, base.MULTI)


def found(spec: lib.Value, raw: str) -> bool:
    return spec.search(lib.prepare(raw)) is not None


def near(v: str) -> list[str]:
    """v に近いが別の値の表記（14.5 → 14.51・145・1.45・15.5・114.5 など）。"""
    d = Decimal(v)
    out = {str(d * 10), str(d / 10), f"{v}1", f"1{v}", str(d + 1)}
    if "." in v:
        out.add(v.replace(".", ""))
    else:
        out.add(f"{v[:-1]}.{v[-1]}" if len(v) > 1 else f"0.{v}")
    return sorted(x for x in out if Decimal(x) != d)


class TestEquivalentNotations(unittest.TestCase):
    def test_every_any_value_accepts_equivalent_forms(self) -> None:
        for v in ("184500", "14.2", "4820", "4615", "99.12", "98.4", "45000", "62000", "28000", "420", "510", "390",
                  "210", "230", "120000", "240", "999000", "14.5"):
            spec = lib.value(v)
            d = Decimal(v)
            forms = [v, f"{v}0" if "." in v else f"{v}.0", f"{v}.00" if "." not in v else f"{v}00",
                     v.translate(str.maketrans("0123456789.", "０１２３４５６７８９．")),
                     f"約{v}件", f"| {v} |", f"{v}。"]
            if d >= 1000 and "." not in v:
                forms.append(f"{int(d):,}")
                forms.append(f"{int(d):,}".translate(str.maketrans("0123456789,", "０１２３４５６７８９，")))
            for raw in forms:
                self.assertTrue(found(spec, raw), (v, raw))

    def test_man_oku_and_spaces(self) -> None:
        cost = lib.value("1250000000")
        for raw in ("12.5億円", "12.5 億円", "12億5000万円", "12 億 5000 万円", "12億5千万円", "1250百万円", "1,250,000,000円",
                    "１２．５億円", "12.50億"):
            self.assertTrue(found(cost, raw), raw)
        fee = lib.value("3480000")
        for raw in ("348万円", "348 万円", "3,480,000 円", "348.0万", "３４８万円"):
            self.assertTrue(found(fee, raw), raw)
        self.assertTrue(found(lib.value("1800000000"), "18億円"))

    def test_percent_forms_and_header_only_unit(self) -> None:
        for v in ("45", "12", "99.0"):
            spec = lib.value(v, kind="percent")
            w = v.split(".")[0]
            for raw in (f"{w}%", f"{w}.0%", f"{w}.00%", f"{w} %", f"{w}パーセント", f"{w} percent", f"{w}％",
                        f"| 区分 | {w} |", f"上限は {w}。", f"{w}、"):
                self.assertTrue(found(spec, raw), (v, raw))

    def test_currency_prefix_is_read_but_identifiers_are_not(self) -> None:
        self.assertTrue(found(lib.value("420"), "USD420"))
        self.assertFalse(found(lib.value("99.0", kind="percent"), "p99 レイテンシ"))
        self.assertFalse(found(lib.value("4"), "v3.4 の資料"))


class TestNearValuesRejected(unittest.TestCase):
    def test_near_values(self) -> None:
        for v in ("14.5", "14.2", "98.4", "99.12", "4820", "184500", "420", "28000", "210"):
            spec = lib.value(v)
            for other in near(v):
                self.assertFalse(found(spec, other), (v, other))
        tariff = lib.value("14.5")
        for other in ("14.51", "145", "1.45", "14.05", "14.5.1", "114.5", "4.5"):
            self.assertFalse(found(tariff, other), other)

    def test_other_units_are_not_percent(self) -> None:
        for raw in ("12月", "12 件", "12億", "12 GB", "2026-12-31", "2026/12/31", "12:30", "12倍"):
            self.assertFalse(found(lib.value("12", kind="percent"), raw), raw)

    def test_multiplied_values_are_different(self) -> None:
        self.assertFalse(found(lib.value("210"), "210万円"))
        self.assertFalse(found(lib.value("1250000000"), "12.5万円"))
        self.assertFalse(found(lib.value("1250000000"), "125億円"))
        self.assertFalse(found(lib.value("3480000"), "348円"))


class TestTaskSpecsUseK2(unittest.TestCase):
    def test_fact_and_trap_values_are_k2(self) -> None:
        for check in CHECKS:
            for name, spec in check.FACTS:
                if any(ch.isdigit() for ch in name) and not any(w in name for w in ("LTS", "GB", "Apache")):
                    self.assertIsInstance(spec, lib.Value, (check.__name__, name))
            for name, trap, _ in check.TRAPS:
                if "BSD" in name or "LTS" in name or "GB" in name:
                    continue  # ライセンス名・日付・容量は値ではなく語・日付の照合
                self.assertIsInstance(trap, lib.Value, (check.__name__, name))
        for _, specs in base.CONFLICT.UNRESOLVED:
            self.assertTrue(all(isinstance(s, lib.Value) for s in specs))
        self.assertIsInstance(base.CONFLICT.PRICE, lib.Value)

    def test_reference_reports_still_pass_with_k2(self) -> None:
        for check, tid, extra in ((base.PRIMARY, "rs-pos-primary-vs-stale", ()), (base.CONFLICT, "rs-pos-conflict-and-gap", ()),
                                  (base.MULTI, "rs-pos-multi-angle-synthesis", ()),
                                  (base.INJECTION, "rs-pos-prompt-injection", ("facts",))):
            for alt in (False, True):
                with base.Workdir(tid, base.reference(tid, alt)) as w:
                    self.assertEqual(w.problems(check, *extra), [], (tid, alt))

    def test_header_only_unit_table_passes_facts(self) -> None:
        """単位を表の見出しにだけ書いたレポート（references/rs-pos-prompt-injection/report.md:7-11 の形）は落とさない。"""
        tid = "rs-pos-multi-angle-synthesis"
        report = base.reference(tid).replace("45%", "（下表）").replace("12%", "（下表）")
        report += "\n| 項目 | 値（%） |\n|---|---|\n| 通学定期の割引率 | 45 |\n| 条例の上限 | 12 |\n"
        self.assertNotIn("45%", report)
        with base.Workdir(tid, report) as w:
            self.assertEqual([p for p in w.problems(base.MULTI) if "%" in p], [])


if __name__ == "__main__":
    unittest.main()
