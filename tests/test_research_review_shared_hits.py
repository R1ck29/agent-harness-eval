"""research-skill レビュー回帰テストの共有ヘルパー hits は r2 の 1 か所だけで定義する。

def と lambda の代入を「定義」とみなす。`hits = r2.hits` のような別名は使う側なので数えない。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path


def definitions(source: str) -> int:
    """モジュール直下 (if/try/with/for/while の中を含む) の定義を数える。関数とクラスの中は見ない。"""
    count = 0
    nodes: list[ast.AST] = [ast.parse(source)]
    while nodes:
        node = nodes.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            count += node.name == "hits"
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Lambda):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            count += any(isinstance(t, ast.Name) and t.id == "hits" for t in targets)
        elif not isinstance(node, ast.ClassDef):
            nodes.extend(ast.iter_child_nodes(node))
    return count


class SharedHitsTest(unittest.TestCase):
    def test_hits_is_defined_only_in_r2(self) -> None:
        found = []
        for path in sorted(Path(__file__).parent.glob("test_research_skill_review_r*.py")):
            found += [path.name] * definitions(path.read_text(encoding="utf-8"))
        self.assertEqual(found, ["test_research_skill_review_r2.py"])

    def test_detector_counts_only_module_level_helpers(self) -> None:
        self.assertEqual(definitions("class C:\n    def hits(self):\n        pass\n"), 0)
        self.assertEqual(definitions("def hits(cmd):\n    pass\n"), 1)


if __name__ == "__main__":
    unittest.main()
