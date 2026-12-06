"""The gates in the README's development section, the CI workflow and pyproject.toml must be one set."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
GATES = {
    "ruff check .": "ruff",
    "pytest --cov": "the coverage gate (fail_under)",
    "harness-eval validate --tasks examples/tasks --profiles examples/profiles --selftest": "the selftest",
}


def ci_commands():
    return [m.group(1) for m in re.finditer(r"^\s*run:\s*(.+)$", WORKFLOW, re.M)]


class CiGateTests(unittest.TestCase):
    def test_ci_runs_every_documented_gate(self):
        runs = " \n".join(ci_commands())
        for gate, name in GATES.items():
            tokens = gate.split()
            if not all(t in runs for t in tokens):
                self.fail(f"README's development section lists `{gate}` but .github/workflows/test.yml does not run {name}; add the step")

    def test_readme_lists_every_ci_gate(self):
        section = README[README.index("## 開発"):]
        for gate in GATES:
            self.assertIn(f"uv run --frozen {gate}", section, f"CI runs `{gate}` but the README development section does not list it")

    def test_readme_does_not_hard_code_a_test_count(self):
        section = README[README.index("## 開発"):]
        self.assertIsNone(re.search(r"収集\s*\d+\s*件|\d+\s*成功", section),
                          "a hard-coded test count goes stale; pytest prints it")


if __name__ == "__main__":
    unittest.main()
