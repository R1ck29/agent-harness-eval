"""Repo-wide mechanical rules whose failure message names the fix."""
import ast
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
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
