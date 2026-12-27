"""uv.lock must record the same project version as pyproject.toml."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "agent-harness-eval"


def _tables(path, header):
    """Top-level string fields of each `header` table (CI の Python 3.10 には tomllib がないので、行単位で読む)."""
    tables, current = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            current = None
            if line.split("#")[0].strip() == header:
                current = {}
                tables.append(current)
        elif current is not None and (field := re.match(r'([\w-]+)\s*=\s*"([^"]*)"', line)):
            current[field[1]] = field[2]
    return tables


class UvLockVersionTests(unittest.TestCase):
    def test_uv_lock_project_version_matches_pyproject(self):
        expected = [t["version"] for t in _tables(ROOT / "pyproject.toml", "[project]")]
        self.assertEqual(len(expected), 1, "pyproject.toml must have one [project] table")
        locked = [t["version"] for t in _tables(ROOT / "uv.lock", "[[package]]") if t["name"] == PACKAGE]
        self.assertEqual(locked, expected, f"uv.lock records a stale {PACKAGE} version: run `uv lock` and commit uv.lock")


if __name__ == "__main__":
    unittest.main()
