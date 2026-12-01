"""読み込みとスキル発火の集計、タスク単位の補助指標を確かめる。"""
from pathlib import Path

import pytest

from harness_eval import metrics
from harness_eval.graders import JudgeConfig, grade_all
from harness_eval.record import TrialRecord
from harness_eval.spec import Grader


def _rec(task: str, passed: bool, **kwargs) -> TrialRecord:
    return TrialRecord(run_id="r", task_id=task, profile_id="p", agent="claude_code", trial=0,
                       cache_key="k", task_hash="t", profile_hash="p", cli_version=None,
                       passed=passed, **kwargs)


@pytest.mark.parametrize(("n", "c", "k", "expected"), [
    (5, 0, 3, 0.0), (5, 3, 3, 1.0), (5, 1, 3, 0.6), (4, 2, 1, 0.5),
    (2, 1, 3, None), (2, 1, 0, None),
])
def test_pass_at_k(n: int, c: int, k: int, expected: float | None) -> None:
    assert metrics.pass_at_k(n, c, k) == expected


def test_summary_bootstraps_task_means() -> None:
    records = [_rec("a", True), _rec("a", True), _rec("a", False),
               _rec("b", False), _rec("c", True, valid=False)]
    summary = metrics.summarize(records, k=2)
    tasks = summary["tasks"]["p"]
    profile = summary["profiles"]["p"]
    assert tasks["a"]["pass_hat_k"] == 1 / 3
    assert tasks["a"]["pass_at_k"] == profile["pass_at_k"] == 1.0
    assert tasks["b"]["pass_at_k"] is None
    assert tasks["c"]["pass_at_1"] is None
    assert profile["pass_at_1"] == 1 / 3
    assert profile["pass_at_1_ci"] == [0.0, 2 / 3]
    assert metrics.summarize(records[:3], k=2)["profiles"]["p"]["pass_at_1_ci"] is None


@pytest.mark.parametrize(("params", "negate", "direction"), [
    ({}, False, "positive"), ({"min": 2}, False, "positive"), ({"max": 0}, False, "negative"),
    ({}, True, "negative"), ({"max": 0}, True, "positive"), ({"max": 3}, False, None), ({"min": 0}, False, None),
])
def test_skill_trigger_direction(params: dict[str, int], negate: bool, direction: str | None) -> None:
    assert Grader("skill_used", {"skill": "s", **params}, negate=negate).trigger_direction == direction
    assert Grader("regex", {"pattern": "x"}).trigger_direction is None


def test_trigger_stats_use_skill_observation(tmp_path: Path) -> None:
    pos = Grader("skill_used", {"skill": "s", "min": 2})
    neg = Grader("skill_used", {"skill": "s"}, negate=True)
    records = [_rec("should", False, skill_calls=["plugin:s"]), _rec("should", True),
               _rec("avoid", False, skill_calls=["s"], skill_detection="heuristic"), _rec("avoid", True),
               _rec("should", False, skill_calls=["s"], valid=False)]
    for rec, grader in zip(records, [pos, pos, neg, neg, pos], strict=True):
        grade_all([grader], rec, tmp_path, JudgeConfig(enabled=False))
    assert records[0].grader_results[0]["status"] == "fail"
    assert records[0].grader_results[0]["target"] == "s"
    assert records[0].grader_results[0]["trigger"] == "positive"
    assert records[2].grader_results[0]["trigger"] == "negative"

    records.append(_rec("old", True, grader_results=[{"type": "skill_used"}, {"type": "skill_used", "trigger": "positive"}]))
    stats = metrics.summarize(records, k=1)["profiles"]["p"]["trigger"]
    assert (stats["positive"], stats["invoked"], stats["negative"], stats["false_triggers"]) == (2, 1, 2, 1)
    assert stats["invocation_rate"] == stats["false_trigger_rate"] == 0.5
    assert stats["invocation_rate_ci"] == pytest.approx([0.09453, 0.90547], abs=1e-5)
    assert stats["false_trigger_rate_ci"] == stats["invocation_rate_ci"]
    assert stats["detection"] == "mixed"
    empty = metrics.trigger_stats([])
    assert empty["invocation_rate"] is empty["false_trigger_rate_ci"] is empty["detection"] is None


def test_harness_load_counts_observed_trials() -> None:
    missing = {"skills": ["x", "x"], "agents": [], "mcp_servers": None, "instructions": None}
    ok = {"skills": [], "agents": [], "mcp_servers": [], "instructions": None}
    records = [_rec("a", False, valid=False, effective={"missing": missing}),
               _rec("a", True, effective={"missing": ok}),
               _rec("b", False, effective={"missing": None}), _rec("b", True)]
    expected = {"checked": 2, "with_missing": 1, "missing": {"skills": {"x": 1}}}
    assert metrics.harness_load(records) == expected
    assert metrics.summarize(records, k=1)["profiles"]["p"]["harness_load"] == expected
