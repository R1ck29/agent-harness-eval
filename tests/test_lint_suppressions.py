"""No suppression comments for tools this repo does not run."""
import io
import tokenize
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "harness_eval"


def type_ignore_lines(source: bytes):
    tokens = tokenize.tokenize(io.BytesIO(source).readline)
    return [t.start[0] for t in tokens if t.type == tokenize.COMMENT and "type: ignore" in t.string]


class TypeIgnoreTests(unittest.TestCase):
    def test_package_has_no_type_ignore(self):
        found = [f"{p.name}:{n}" for p in sorted(PACKAGE.glob("*.py")) for n in type_ignore_lines(p.read_bytes())]
        self.assertEqual(found, [], "no type checker runs in CI, so `# type: ignore` suppresses nothing: delete it "
                                    "(or add mypy/pyright to .github/workflows/test.yml first)")

    def test_detector_sees_a_comment_but_not_a_string(self):
        self.assertEqual(type_ignore_lines(b"x = 1  # type: ignore[assignment]\ny = '# type: ignore'\n"), [1])


if __name__ == "__main__":
    unittest.main()
