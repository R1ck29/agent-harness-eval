"""The gates in the README's development section, the CI workflow and pyproject.toml must be one set."""
import re
import shlex
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
PYPROJECT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
STEPS = [s for job in yaml.safe_load((ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8"))["jobs"].values()
         for s in job["steps"]]
GATES = {
    "ruff": ["ruff", "check", "."],
    "coverage gate": ["pytest", "--cov"],
    "selftest": ["harness-eval", "validate", "--tasks", "examples/tasks", "--profiles", "examples/profiles", "--selftest"],
}


def words(command):
    return shlex.split(command, comments=True)


def contains(command, gate):
    ws = words(command)
    return all(w in ws for w in gate)


def development_commands():
    start = README.index("\n## 開発")
    body = start + len("\n## 開発")
    nxt = re.search(r"^## ", README[body:], re.M)
    section = README[body: body + nxt.start()] if nxt else README[body:]
    block = "\n".join(re.findall(r"```bash\n(.*?)```", section, re.S))
    return [line for line in block.splitlines() if line.strip()]


class CiGateTests(unittest.TestCase):
    def test_each_gate_runs_in_exactly_one_enabled_ci_step_on_ubuntu_py313(self):
        for name, gate in GATES.items():
            steps = [s for s in STEPS if "run" in s and "\n" not in s["run"].strip() and contains(s["run"], gate)]
            self.assertEqual(len(steps), 1, f"the {name} (`{' '.join(gate)}`) must be one single-command step in .github/workflows/test.yml")
            condition = str(steps[0].get("if", ""))
            self.assertIn("ubuntu-latest", condition, f"{name} step must be gated to the ubuntu job: {condition!r}")
            self.assertIn("3.13", condition, f"{name} step must be gated to python 3.13: {condition!r}")
            self.assertNotIn("false", condition.lower())

    def test_plain_pytest_step_covers_every_other_cell(self):
        plain = [s for s in STEPS if "run" in s and contains(s["run"], ["pytest"]) and not contains(s["run"], ["--cov"])]
        self.assertEqual(len(plain), 1)
        self.assertIn("!(", str(plain[0].get("if", "")), "plain pytest must be the exact complement of the coverage cell")

    def test_readme_development_section_lists_every_gate_as_a_command(self):
        commands = development_commands()
        for name, gate in GATES.items():
            self.assertTrue(any(contains(c, gate) and c.lstrip().startswith("uv run --frozen") for c in commands),
                            f"README development section must list the {name} as `uv run --frozen {' '.join(gate)}`")

    def test_coverage_floor_is_configured(self):
        match = re.search(r"^fail_under\s*=\s*(\d+)", PYPROJECT, re.M)
        self.assertTrue(match and int(match.group(1)) >= 80, "pyproject.toml [tool.coverage.report] fail_under must stay >= 80")

    def test_readme_does_not_hard_code_a_test_count(self):
        self.assertIsNone(re.search(r"収集\s*\d+\s*件|\d+\s*成功", "\n".join(development_commands())),
                          "a hard-coded test count goes stale; pytest prints it")


if __name__ == "__main__":
    unittest.main()
