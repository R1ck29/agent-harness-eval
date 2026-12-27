"""Repo-wide mechanical rules whose failure message names the fix."""
import ast
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SHARED_HELPERS = TESTS / "fd_helpers.py"
SHARED_NAMES = {"fd_count", "FaultOs", "FailingOs"}
MUTATORS = {"insert", "append", "extend", "clear", "pop", "remove", "reverse", "sort", "__setitem__", "__delitem__", "__iadd__", "__imul__"}


def _is_sys_path(node, aliases):
    subscripted = isinstance(node, ast.Subscript)
    while isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Name):
        # 直接インポートした名前は、添字なしの代入や del なら再束縛するだけ
        return node.id in aliases and (subscripted or isinstance(node.ctx, ast.Load))
    return (isinstance(node, ast.Attribute) and node.attr == "path"
            and isinstance(node.value, ast.Name) and node.value.id == "sys")


def sys_path_edits(path):
    edits = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    aliases = {a.asname or "path" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "sys"
               for a in n.names if a.name in ("path", "*")}
    for node in ast.walk(tree):
        call = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATORS and _is_sys_path(node.func.value, aliases))
        # 代入・拡張代入・del・アンパックの代入先は、どれも Store か Del の文脈になる
        target = isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)) and _is_sys_path(node, aliases)
        # path += [...] は名前への Store に見えるが、リストをその場で変える
        augmented = isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id in aliases
        if call or target or augmented:
            edits.append(node.lineno)
    return [f"{path.name}:{line}" for line in sorted(set(edits))]


def shared_helper_copies(path):
    """モジュール直下の共有ヘルパーと同じ名前の def・class の行（if・for・match などの文の中も含む）。代入や内包表記の変数は数えない。"""
    found, stack = [], list(ast.parse(path.read_text(encoding="utf-8")).body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in SHARED_NAMES:
                found.append((node.lineno, node.name))
        else:
            # 式には def も class も書けないので辿らない
            stack.extend(c for c in ast.iter_child_nodes(node) if not isinstance(c, ast.expr))
    return [f"{path.relative_to(TESTS) if path.is_relative_to(TESTS) else path.name}:{line} {name}" for line, name in sorted(found)]


class SharedHelperTests(unittest.TestCase):
    def test_shared_helpers_are_defined_only_in_fd_helpers(self):
        found = [e for p in sorted(TESTS.rglob("*.py")) if p != SHARED_HELPERS for e in shared_helper_copies(p)]
        self.assertEqual(found, [], "delete the copy and import it: from fd_helpers import fd_count, FaultOs, FailingOs "
                                    "(shared test helpers live in tests/fd_helpers.py)")

    def test_detector_sees_a_module_level_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.py"
            # import・代入・内包表記の変数と、関数・クラスの中の定義は、モジュール直下の複製ではない
            lines = ["from fd_helpers import FaultOs", "def fd_count(): pass", "if True:", "    class FailingOs: pass",
                     "try:", "    pass", "except OSError:", "    class FaultOs: pass",
                     "with open('x'):", "    async def fd_count(): pass",
                     "FaultOs = None", "[fd_count for fd_count in []]",
                     "def f():", "    def fd_count(): pass", "class C:", "    class FaultOs: pass",
                     "for _ in []:", "    def fd_count(): pass", "else:", "    class FaultOs: pass",
                     "while False:", "    class FailingOs: pass",
                     "match 0:", "    case 0:", "        def fd_count(): pass"]
            sample.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertEqual(shared_helper_copies(sample), ["sample.py:2 fd_count", "sample.py:4 FailingOs",
                                                            "sample.py:8 FaultOs", "sample.py:10 fd_count",
                                                            "sample.py:18 fd_count", "sample.py:20 FaultOs",
                                                            "sample.py:22 FailingOs", "sample.py:25 fd_count"])


class SysPathTests(unittest.TestCase):
    def test_tests_do_not_edit_sys_path(self):
        found = [e for p in sorted(TESTS.glob("*.py")) for e in sys_path_edits(p)]
        self.assertEqual(found, [], "delete the sys.path edit: pyproject.toml [tool.pytest.ini_options] pythonpath "
                                    "already puts the repo root and tests/ on the path (and the package is installed editable)")

    def test_detector_sees_a_sys_path_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.py"
            sample.write_text("import sys\nsys.path.insert(0, 'x')\ntext = \"sys.path.insert(0, 'y')\"\nsys.path[:0] = ['z']\nsys.path += ['w']\n", encoding="utf-8")
            self.assertEqual(sys_path_edits(sample), ["sample.py:2", "sample.py:4", "sample.py:5"])

    def test_detector_sees_destructive_sys_path_edits(self):
        lines = ["sys.path.clear()", "sys.path.pop(0)", "sys.path.remove('x')", "sys.path.reverse()", "sys.path.sort()",
                 "sys.path.__setitem__(0, 'x')", "sys.path.__delitem__(0)", "sys.path.__iadd__(['x'])",
                 "del sys.path[0]", "del sys.path[:]", "del sys.path", "x, sys.path[0] = 1, 'x'", "sys.path: list = []"]
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.py"
            sample.write_text("\n".join(["import sys", *lines, "sys.path.index('x')", "del sys.modules['x']"]) + "\n", encoding="utf-8")
            self.assertEqual(sys_path_edits(sample), [f"sample.py:{n}" for n in range(2, len(lines) + 2)])

    def test_detector_sees_edits_through_a_direct_import(self):
        lines = ["from sys import path", "from sys import path as p", "path.insert(0, 'x')", "p.append('x')",
                 "path[0] = 'x'", "del p[:]", "path += ['x']"]
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.py"
            # 名前の再束縛や読み取りは sys.path を変えない
            sample.write_text("\n".join([*lines, "path.index('x')", "path = 'x'", "del p"]) + "\n", encoding="utf-8")
            self.assertEqual(sys_path_edits(sample), [f"sample.py:{n}" for n in range(3, len(lines) + 1)])


if __name__ == "__main__":
    unittest.main()
