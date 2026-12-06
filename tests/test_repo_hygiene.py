"""Repo-wide mechanical rules whose failure message names the fix."""
import ast
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def sys_path_edits(path):
    edits = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"insert", "append", "extend"}
                and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "path"
                and isinstance(node.func.value.value, ast.Name) and node.func.value.value.id == "sys"):
            edits.append(f"{path.name}:{node.lineno}")
    return edits


class SysPathTests(unittest.TestCase):
    def test_tests_do_not_edit_sys_path(self):
        found = [e for p in sorted(TESTS.glob("*.py")) for e in sys_path_edits(p)]
        self.assertEqual(found, [], "delete the sys.path edit: pyproject.toml [tool.pytest.ini_options] pythonpath "
                                    "already puts the repo root and tests/ on the path (and the package is installed editable)")

    def test_detector_sees_a_sys_path_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.py"
            sample.write_text("import sys\nsys.path.insert(0, 'x')\ntext = \"sys.path.insert(0, 'y')\"\n", encoding="utf-8")
            self.assertEqual(sys_path_edits(sample), ["sample.py:2"])


if __name__ == "__main__":
    unittest.main()
