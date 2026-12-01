"""読み込みとスキル発火の集計、タスク単位の補助指標を確かめる。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness_eval import metrics
from harness_eval.graders import JudgeConfig, grade_all
from harness_eval.record import TrialRecord
from harness_eval.spec import Grader


def _rec(task: str, passed: bool, **kwargs) -> TrialRecord:
    return TrialRecord(run_id="r", task_id=task, profile_id="p", agent="claude_code", trial=0,
                       cache_key="k", task_hash="t", profile_hash="p", cli_version=None,
                       passed=passed, **kwargs)


class PassAtKTest(unittest.TestCase):
    def test_unbiased_estimator(self) -> None:
        cases = [
            (5, 0, 3, 0.0), (5, 3, 3, 1.0), (5, 1, 3, 0.6), (4, 2, 1, 0.5),
            (2, 1, 3, None), (2, 1, 0, None),
        ]
        for n, c, k, expected in cases:
            with self.subTest(n=n, c=c, k=k):
                self.assertEqual(metrics.pass_at_k(n, c, k), expected)


class SummaryBootstrapTest(unittest.TestCase):
    def test_summary_bootstraps_task_means(self) -> None:
        records = [_rec("a", True), _rec("a", True), _rec("a", False),
                   _rec("b", False), _rec("c", True, valid=False)]
        summary = metrics.summarize(records, k=2)
        tasks = summary["tasks"]["p"]
        profile = summary["profiles"]["p"]
        self.assertEqual(tasks["a"]["pass_hat_k"], 1 / 3)
        self.assertEqual(tasks["a"]["pass_at_k"], 1.0)
        self.assertEqual(profile["pass_at_k"], 1.0)
        self.assertIsNone(tasks["b"]["pass_at_k"])
        self.assertIsNone(tasks["c"]["pass_at_1"])
        self.assertEqual(profile["pass_at_1"], 1 / 3)
        self.assertEqual(profile["pass_at_1_ci"], [0.0, 2 / 3])
        self.assertIsNone(metrics.summarize(records[:3], k=2)["profiles"]["p"]["pass_at_1_ci"])


class TriggerDirectionTest(unittest.TestCase):
    def test_skill_trigger_direction(self) -> None:
        cases = [
            ({}, False, "positive"), ({"min": 2}, False, "positive"), ({"max": 0}, False, "negative"),
            ({}, True, "negative"), ({"max": 0}, True, "positive"), ({"max": 3}, False, None),
            ({"min": 0}, False, None), ({"min": 2}, True, None), ({"max": 2}, True, "positive"),
        ]
        for params, negate, direction in cases:
            with self.subTest(params=params, negate=negate):
                self.assertEqual(
                    Grader("skill_used", {"skill": "s", **params}, negate=negate).trigger_direction,
                    direction,
                )
        self.assertIsNone(Grader("regex", {"pattern": "x"}).trigger_direction)


class TriggerStatsTest(unittest.TestCase):
    def test_trigger_stats_use_skill_observation(self) -> None:
        pos = Grader("skill_used", {"skill": "s", "min": 2})
        neg = Grader("skill_used", {"skill": "s"}, negate=True)
        records = [_rec("should", False, skill_calls=["plugin:s"]), _rec("should", True),
                   _rec("avoid", False, skill_calls=["s"], skill_detection="heuristic"), _rec("avoid", True),
                   _rec("should", False, skill_calls=["s"], valid=False)]
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            for rec, grader in zip(records, [pos, pos, neg, neg, pos], strict=True):
                grade_all([grader], rec, workdir, JudgeConfig(enabled=False))
        self.assertEqual(records[0].grader_results[0]["status"], "fail")
        self.assertEqual(records[0].grader_results[0]["target"], "s")
        self.assertEqual(records[0].grader_results[0]["trigger"], "positive")
        self.assertEqual(records[2].grader_results[0]["trigger"], "negative")

        records.append(_rec("old", True, grader_results=[{"type": "skill_used"}, {"type": "skill_used", "trigger": "positive"}]))
        stats = metrics.summarize(records, k=1)["profiles"]["p"]["trigger"]
        self.assertEqual((stats["positive"], stats["invoked"], stats["negative"], stats["false_triggers"]), (2, 1, 2, 1))
        self.assertEqual(stats["invocation_rate"], 0.5)
        self.assertEqual(stats["false_trigger_rate"], 0.5)
        self.assertAlmostEqual(stats["invocation_rate_ci"][0], 0.09453, places=5)
        self.assertAlmostEqual(stats["invocation_rate_ci"][1], 0.90547, places=5)
        self.assertEqual(stats["false_trigger_rate_ci"], stats["invocation_rate_ci"])
        self.assertEqual(stats["detection"], "mixed")
        empty = metrics.trigger_stats([])
        self.assertIsNone(empty["invocation_rate"])
        self.assertIsNone(empty["false_trigger_rate_ci"])
        self.assertIsNone(empty["detection"])


class HarnessLoadTest(unittest.TestCase):
    def test_harness_load_counts_observed_trials(self) -> None:
        missing = {"skills": ["x", "x"], "agents": [], "mcp_servers": None, "instructions": None}
        ok = {"skills": [], "agents": [], "mcp_servers": [], "instructions": None}
        records = [_rec("a", False, valid=False, effective={"missing": missing}),
                   _rec("a", True, effective={"missing": ok}),
                   _rec("b", False, effective={"missing": None}), _rec("b", True)]
        expected = {"checked": 2, "with_missing": 1, "missing": {"skills": {"x": 1}}}
        self.assertEqual(metrics.harness_load(records), expected)
        self.assertEqual(metrics.summarize(records, k=1)["profiles"]["p"]["harness_load"], expected)


if __name__ == "__main__":
    unittest.main()
