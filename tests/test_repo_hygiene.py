"""Repo-wide mechanical rules whose failure message names the fix."""
import ast
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
MUTATORS = {"insert", "append", "extend", "clear", "pop", "remove", "reverse", "sort", "__setitem__", "__delitem__", "__iadd__", "__imul__"}


def _is_sys_path(node):
    while isinstance(node, ast.Subscript):
        node = node.value
    return (isinstance(node, ast.Attribute) and node.attr == "path"
            and isinstance(node.value, ast.Name) and node.value.id == "sys")


def sys_path_edits(path):
    edits = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        call = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATORS and _is_sys_path(node.func.value))
        # 代入・拡張代入・del・アンパックの代入先は、どれも Store か Del の文脈になる
        target = isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)) and _is_sys_path(node)
        if call or target:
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


if __name__ == "__main__":
    unittest.main()
