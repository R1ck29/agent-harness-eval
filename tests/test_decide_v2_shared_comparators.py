"""decide_v2 の比較関数（_ge・_gt・_lt）は summarize_research_run（v1）のものを共有し、自前で定義しない。"""
from __future__ import annotations

import ast
import unittest

import test_research_skill_suite as base

V2 = base.load_check("decide_v2")
NAMES = ("_ge", "_gt", "_lt")


class SharedComparators(unittest.TestCase):
    def test_decide_v2_does_not_define_comparators(self):
        tree = ast.parse((base.CHECKS / "decide_v2.py").read_text(encoding="utf-8"))
        defined = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES]
        self.assertEqual(defined, [], "decide_v2.py は比較関数を定義せず、v1 のものを使う")

    def test_decide_v2_comparators_are_v1_objects(self):
        for name in NAMES:
            with self.subTest(name=name):
                self.assertIs(getattr(V2, name), getattr(V2.v1, name))


if __name__ == "__main__":
    unittest.main()
