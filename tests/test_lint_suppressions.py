"""No suppression comments for tools this repo does not run."""
import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "harness_eval"


def type_ignore_lines(source: str):
    return [ignore.lineno for ignore in ast.parse(source, type_comments=True).type_ignores]


class TypeIgnoreTests(unittest.TestCase):
    def test_package_has_no_type_ignore(self):
        files = sorted(PACKAGE.rglob("*.py"))
        self.assertTrue(files, f"{PACKAGE} has no python files; the scan would pass vacuously")
        found = [f"{p.relative_to(PACKAGE)}:{n}" for p in files for n in type_ignore_lines(p.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "no type checker runs in CI, so `# type: ignore` suppresses nothing: delete it "
                                    "(or add mypy/pyright to .github/workflows/test.yml first)")

    def test_detector_sees_directives_in_any_spelling_but_not_prose_or_strings(self):
        source = ("a = 1  # type: ignore[assignment]\nb = 1  # type:ignore\nc = 1  # type:  ignore\n"
                  "d = '# type: ignore'\n# mentions type: ignore in prose\n")
        self.assertEqual(type_ignore_lines(source), [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
