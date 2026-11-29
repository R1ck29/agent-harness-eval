"""ツール結果の切り詰め記録（result_chars / truncated）: パーサ・tool_used の truncated・旧記録の読み込み。"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness_eval.adapters import ClaudeAdapter, CodexAdapter  # noqa: E402
from harness_eval.graders import JudgeConfig, grade_all  # noqa: E402
from harness_eval.record import TrialRecord  # noqa: E402
from harness_eval.spec import Grader  # noqa: E402


def _j(o) -> str:
    return json.dumps(o, ensure_ascii=False)


def _claude(name: str, content, is_error=False) -> list[str]:
    return [
        _j({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": name, "input": {}}]}}),
        _j({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": content,
                                                      "is_error": is_error}]}}),
        _j({"type": "result", "subtype": "success", "result": "ok"}),
    ]


def _codex(output) -> list[str]:
    item = {"type": "command_execution", "command": "cat f", "status": "completed", "exit_code": 0}
    if output is not None:
        item["aggregated_output"] = output
    return [_j({"type": "item.completed", "item": item})]


def _call(lines, adapter):
    return adapter.parse(lines).tool_calls[0]


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.cc = ClaudeAdapter(executable=["x"])

    def test_claude_full_read(self):
        c = _call(_claude("Read", [{"type": "text", "text": "abc"}, {"type": "text", "text": "de"}]), self.cc)
        self.assertEqual((c.result_chars, c.truncated), (5, False))

    def test_claude_cut_off_read(self):
        msg = "File content (31000 tokens) exceeds maximum allowed tokens (25000). Use offset and limit."
        c = _call(_claude("Read", msg, is_error=True), self.cc)
        self.assertEqual((c.result_chars, c.truncated, c.is_error), (len(msg), True, True))

    def test_claude_bash_output_too_large(self):
        c = _call(_claude("Bash", "Error: Output too large (2.1MB). Full output saved to: /tmp/x"), self.cc)
        self.assertTrue(c.truncated)

    def test_claude_characters_truncated_marker(self):
        c = _call(_claude("Bash", "head\n[... 5000 characters truncated]"), self.cc)
        self.assertTrue(c.truncated)

    def test_claude_persisted_output_markers(self):
        for text in ("Note: the output exceeded the persist byte limit; the saved file contains only the first 2KB",
                     "<persisted-output>\nSaved to /tmp/x\n</persisted-output>"):
            self.assertTrue(_call(_claude("Bash", text), self.cc).truncated, text)

    def test_codex_marker_and_unknown(self):
        cx = CodexAdapter(executable=["x"])
        out = "Total output lines: 900\n\nabc"
        c = _call(_codex(out), cx)
        self.assertEqual((c.result_chars, c.truncated), (len(out), True))
        c = _call(_codex("plain output"), cx)
        self.assertEqual((c.result_chars, c.truncated), (12, None))  # 不明のまま
        c = _call(_codex(None), cx)
        self.assertEqual((c.result_chars, c.truncated), (None, None))


class GraderTests(unittest.TestCase):
    CALLS = [{"name": "Read", "input": {}, "truncated": True}, {"name": "Read", "input": {}, "truncated": False},
             {"name": "Read", "input": {}, "truncated": None}, {"name": "Read", "input": {}}]

    def _n(self, **p):
        r = TrialRecord(run_id="r", task_id="t", profile_id="p", agent="claude_code", trial=0, cache_key="k",
                        task_hash="th", profile_hash="ph", cli_version="v", tool_calls=self.CALLS)
        grade_all([Grader(type="tool_used", params={"tool": "Read", **p})], r, Path("."), JudgeConfig(enabled=False))
        return r.grader_results[0]["status"]

    def test_filters(self):
        self.assertEqual(self._n(truncated=True, min=1, max=1), "pass")
        self.assertEqual(self._n(truncated=False, min=1, max=1), "pass")  # None / キーなしは数えない
        self.assertEqual(self._n(truncated=True, max=0), "fail")
        self.assertEqual(self._n(min=4, max=4), "pass")  # 指定なしは全件

    def test_spec_rejects_non_bool_truncated(self):
        from harness_eval.spec import SpecError, parse_grader
        for bad in (None, "true", 1):
            with self.assertRaises(SpecError):
                parse_grader(Path("t.yaml"), 0, {"type": "tool_used", "tool": "Read", "truncated": bad})
        for ok in (True, False):
            parse_grader(Path("t.yaml"), 0, {"type": "tool_used", "tool": "Read", "truncated": ok})

    def test_old_dict_without_key_never_matches(self):
        r = TrialRecord(run_id="r", task_id="t", profile_id="p", agent="codex", trial=0, cache_key="k",
                        task_hash="th", profile_hash="ph", cli_version="v", tool_calls=[{"name": "Read", "input": {}}])
        for want in (True, False):
            grade_all([Grader(type="tool_used", params={"tool": "Read", "truncated": want, "min": 1})], r, Path("."),
                      JudgeConfig(enabled=False))
            self.assertEqual(r.grader_results[0]["status"], "fail")

    def test_none_never_matches(self):
        r = TrialRecord.from_dict({"run_id": "r", "task_id": "t", "profile_id": "p", "agent": "codex", "trial": 0,
                                   "cache_key": "k", "task_hash": "th", "profile_hash": "ph", "cli_version": "v",
                                   "tool_calls": [{"name": "Read", "input": {}, "is_error": False, "from_subagent": False}]})
        for want in (True, False):
            grade_all([Grader(type="tool_used", params={"tool": "Read", "truncated": want, "max": 0})], r, Path("."),
                      JudgeConfig(enabled=False))
            self.assertEqual(r.grader_results[0]["status"], "pass")
            self.assertIn("0", r.grader_results[0]["reason"])


if __name__ == "__main__":
    unittest.main()
