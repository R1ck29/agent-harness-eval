"""CLI を呼ぶ helper `run_cli` は tests/cli_helpers.py の 1 か所だけに置く（各テストファイルに写さない）。"""
import ast
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def module_level_defs(tree: ast.Module, name: str) -> list[int]:
    """モジュール直下（if / for / match などの文の中も含み、関数・クラスの中は除く）で name の関数定義か lambda の代入がある行。"""
    lines, stack = [], list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == name:
                lines.append(node.lineno)
        elif isinstance(node, ast.ClassDef):
            continue
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if isinstance(node.value, ast.Lambda) and any(
                    isinstance(t, ast.Name) and t.id == name for t in targets):
                lines.append(node.lineno)
        else:  # 式には降りない（内包表記の変数を数えない）
            stack.extend(child for child in ast.iter_child_nodes(node)
                         if isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)))
    return sorted(lines)


class SharedRunCli(unittest.TestCase):
    def test_run_cli_is_defined_only_in_cli_helpers(self):
        found = [f"{path.relative_to(TESTS).as_posix()}:{line}"
                 for path in sorted(TESTS.rglob("*.py"))
                 if path != TESTS / "cli_helpers.py"
                 for line in module_level_defs(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), "run_cli")]
        self.assertEqual(found, [], "run_cli は定義せず `from cli_helpers import run_cli` を使う")

    def test_detector_flags_only_module_level_definitions(self):
        def lines(source: str) -> list[int]:
            return module_level_defs(ast.parse(source), "run_cli")

        self.assertEqual(lines("[run_cli for run_cli in helpers]\n"
                               "x = {run_cli: 1 for run_cli in helpers}\n"
                               "run_cli: Callable\n"
                               "def f():\n    def run_cli(): pass\n"
                               "class C:\n    run_cli = lambda: 0\n"), [])
        self.assertEqual(lines("def run_cli(): pass\n"
                               "run_cli = lambda: 0\n"
                               "run_cli: Callable = lambda: 0\n"
                               "if a:\n    pass\nelse:\n    async def run_cli(): pass\n"
                               "try:\n    pass\nexcept E:\n    def run_cli(): pass\n"
                               "with c:\n    run_cli = lambda: 0\n"
                               "for x in y:\n    def run_cli(): pass\n"
                               "while c:\n    run_cli = lambda: 0\n"
                               "match v:\n    case 1:\n        def run_cli(): pass\n"), [1, 2, 3, 7, 11, 13, 15, 17, 20])


if __name__ == "__main__":
    unittest.main()
