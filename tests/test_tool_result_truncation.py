"""ツール結果の切り詰め記録（result_chars / truncated）: パーサ・tool_used の truncated・旧記録の読み込み・レポート。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness_eval.adapters import ClaudeAdapter, CodexAdapter  # noqa: E402
from harness_eval.graders import JudgeConfig, grade_all  # noqa: E402
from harness_eval.record import TrialRecord  # noqa: E402
from harness_eval.report import _tools_line  # noqa: E402
from harness_eval.spec import Grader, SpecError, lint, load_profile, load_task, parse_grader  # noqa: E402

_ABSENT = object()


def _j(o) -> str:
    return json.dumps(o, ensure_ascii=False)


def _claude(name: str, content=_ABSENT, is_error=False, with_result=True) -> list[str]:
    res = {"type": "tool_result", "tool_use_id": "t1", "is_error": is_error}
    if content is not _ABSENT:
        res["content"] = content
    lines = [_j({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": name, "input": {}}]}})]
    if with_result:
        lines.append(_j({"type": "user", "message": {"content": [res]}}))
    return lines + [_j({"type": "result", "subtype": "success", "result": "ok"})]


def _codex_item(item: dict) -> list[str]:
    return [_j({"type": "item.completed", "item": item})]


def _codex(output) -> list[str]:
    item = {"type": "command_execution", "command": "cat f", "status": "completed", "exit_code": 0}
    if output is not None:
        item["aggregated_output"] = output
    return _codex_item(item)


def _call(lines, adapter):
    return adapter.parse(lines).tool_calls[0]


def _rec(calls, agent="claude_code") -> TrialRecord:
    return TrialRecord(run_id="r", task_id="t", profile_id="p", agent=agent, trial=0, cache_key="k",
                       task_hash="th", profile_hash="ph", cli_version="v", tool_calls=calls)


def _grade(rec: TrialRecord, negate=False, **p) -> dict:
    grade_all([Grader(type="tool_used", params={"tool": "Read", **p}, negate=negate)], rec, Path("."),
              JudgeConfig(enabled=False))
    return rec.grader_results[0]


class ClaudeParserTests(unittest.TestCase):
    def setUp(self):
        self.cc = ClaudeAdapter(executable=["x"])

    def _tr(self, *a, **kw):
        c = _call(_claude(*a, **kw), self.cc)
        return c.result_chars, c.truncated

    def test_full_read(self):
        self.assertEqual(self._tr("Read", [{"type": "text", "text": "abc"}, {"type": "text", "text": "de"}]), (5, False))

    def test_cut_off_read_needs_is_error(self):
        msg = "File content (31000 tokens) exceeds maximum allowed tokens (25000). Use offset and limit."
        c = _call(_claude("Read", msg, is_error=True), self.cc)
        self.assertEqual((c.result_chars, c.truncated, c.is_error), (len(msg), True, True))
        self.assertEqual(self._tr("Read", msg), (len(msg), False))  # エラーでなければファイルの中身

    def test_head_markers(self):
        for text in ("Error: Output too large (2.1MB). Full output saved to: /tmp/x",
                     "[... 5000 characters truncated]\ntail",
                     "head\n[... 5000 characters truncated]",
                     "line1\nline2\n[... 5000 characters truncated]\ntail",
                     "Note: the output exceeded the persist byte limit; the saved file contains only the first 2KB",
                     "  \n<persisted-output>\nSaved to /tmp/x\n</persisted-output>"):
            self.assertTrue(self._tr("Bash", text)[1], text)

    def test_marker_in_list_of_text_blocks(self):
        blocks = [{"type": "text", "text": "<persisted-output>\nOutput too large (3MB)"}, {"type": "text", "text": "\n</persisted-output>"}]
        self.assertTrue(self._tr("Bash", blocks)[1])

    def test_markers_inside_file_content_do_not_match(self):
        for text in ("line1\n<persisted-output>\n", "x = 1\nmsg = 'Output too large ('\n",
                     'adapters.py:86:_X = ("characters truncated]")',
                     'file.py:42:[... 5000 characters truncated]',
                     "doc\nexceeds maximum allowed tokens"):
            self.assertEqual(self._tr("Read", text), (len(text), False), text)

    def test_unknown_content_stays_none(self):
        self.assertEqual(self._tr("Read"), (None, None))  # content なし
        self.assertEqual(self._tr("Read", None), (None, None))
        self.assertEqual(self._tr("Read", {"x": 1}), (None, None))
        self.assertEqual(self._tr("Read", [{"type": "image", "source": {}}]), (None, None))
        self.assertEqual(self._tr("Read", "Read", with_result=False), (None, None))  # tool_result が来ない

    def test_empty_content_is_zero(self):
        self.assertEqual(self._tr("Bash", ""), (0, False))
        self.assertEqual(self._tr("Bash", []), (0, False))


class CodexParserTests(unittest.TestCase):
    def setUp(self):
        self.cx = CodexAdapter(executable=["x"])

    def test_truncation_markers(self):
        for kind in ("tokens", "chars"):
            out = f"Total output lines: 900\n\nhead\n…1234 {kind} truncated…\ntail"
            c = _call(_codex(out), self.cx)
            self.assertEqual((c.result_chars, c.truncated), (len(out), True), kind)

    def test_partial_markers_stay_unknown(self):
        for out in ("Total output lines: 900\n\nabc",  # 本文の目印なし
                    "log\nTotal output lines: 3\n…12 tokens truncated…",  # 先頭でない
                    "head\n…12 chars truncated…",  # 先頭の行がない
                    "plain output"):
            c = _call(_codex(out), self.cx)
            self.assertEqual((c.result_chars, c.truncated), (len(out), None), out)
        c = _call(_codex(None), self.cx)
        self.assertEqual((c.result_chars, c.truncated), (None, None))

    def test_non_shell_items_unknown(self):
        for item in ({"type": "mcp_tool_call", "server": "s", "tool": "t", "arguments": {}, "status": "completed"},
                     {"type": "file_change", "changes": [], "status": "completed"},
                     {"type": "web_search", "query": "q"}):
            c = _call(_codex_item(item), self.cx)
            self.assertEqual((c.result_chars, c.truncated), (None, None), item["type"])


class GraderTests(unittest.TestCase):
    CALLS = [{"name": "Read", "input": {}, "truncated": True}, {"name": "Read", "input": {}, "truncated": False},
             {"name": "Read", "input": {}, "truncated": None}, {"name": "Read", "input": {}}]

    def _st(self, calls=None, **p):
        return _grade(_rec(self.CALLS if calls is None else calls), **p)["status"]

    def test_confirmed_bounds(self):
        known = self.CALLS[:2]
        self.assertEqual(self._st(known, truncated=True, min=1, max=1), "pass")
        self.assertEqual(self._st(known, truncated=False, min=1, max=1), "pass")
        self.assertEqual(self._st(known, truncated=True, max=0), "fail")
        self.assertEqual(self._st(min=4, max=4), "pass")  # 指定なしは全件（不明も数える）

    def test_unknown_straddling_is_not_run(self):
        r = _grade(_rec(self.CALLS), truncated=True, max=1)  # 確定 1、不明 2 → 1〜3
        self.assertEqual(r["status"], "not_run")
        self.assertIn("不明な呼び出しが 2 件", r["reason"])
        self.assertEqual(self._st(truncated=False, min=2), "not_run")

    def test_unknown_but_decided(self):
        self.assertEqual(self._st(truncated=True, min=1), "pass")  # どう数えても >= 1
        self.assertEqual(self._st(truncated=True, max=0), "fail")  # 確定 1 で既に超過
        self.assertEqual(self._st(truncated=True, min=4), "fail")  # 1 + 2 でも届かない
        self.assertEqual(self._st(truncated=True, max=5), "pass")

    def test_codex_guard_pattern_is_not_run(self):
        """不明だけの Codex の試行で truncated: true, max: 0 が黙って合格しない。false, min: 1 も黙って不合格にならない。"""
        calls = [{"name": "Read", "input": {}, "truncated": None}]
        self.assertEqual(self._st(calls, truncated=True, max=0), "not_run")
        self.assertEqual(self._st(calls, truncated=False, min=1), "not_run")
        r = _rec(calls)
        self.assertEqual(_grade(r, negate=True, truncated=True)["status"], "not_run")
        self.assertIsNone(r.score)  # 分母から外れる

    def test_old_dict_without_key_is_unknown(self):
        old = [{"name": "Read", "input": {}, "is_error": False, "from_subagent": False}]
        r = TrialRecord.from_dict({**_rec(old, agent="codex").to_dict(), "tool_calls": old})
        for want in (True, False):
            self.assertEqual(_grade(r, truncated=want, min=1)["status"], "not_run")

    def test_combined_filters(self):
        calls = [{"name": "Read", "input": {"file_path": "/a/big.csv"}, "truncated": True},
                 {"name": "Read", "input": {"file_path": "/a/small.txt"}, "truncated": None},
                 {"name": "Read", "input": {"file_path": "/a/sub.csv"}, "truncated": True, "from_subagent": True}]
        # input_match で不明な呼び出しを外せば判定できる
        self.assertEqual(self._st(calls, truncated=True, input_match=r"\.csv\"", min=2, max=2), "pass")
        self.assertEqual(self._st(calls, truncated=True, input_match=r"\.csv\"", include_subagents=False, min=1, max=1), "pass")
        self.assertEqual(self._st(calls, truncated=True, input_match=r"\.csv\"", include_subagents=False, max=0), "fail")
        r = _rec(calls)
        self.assertEqual(_grade(r, negate=True, truncated=True, input_match=r"big", max=0)["status"], "pass")
        self.assertEqual(self._st(calls, truncated=True, input_match=r"small", max=0), "not_run")

    def test_grader_rejects_non_bool_truncated(self):
        """parse_grader を通さずに作った Grader でも、None などで不明な呼び出しに一致させない。"""
        for bad in (None, "true", 1):
            r = _grade(_rec(self.CALLS), truncated=bad, min=0)
            self.assertEqual(r["status"], "fail")
            self.assertIn("採点エラー", r["reason"])

    def test_spec_rejects_non_bool_truncated(self):
        for bad in (None, "true", 1):
            with self.assertRaises(SpecError):
                parse_grader(Path("t.yaml"), 0, {"type": "tool_used", "tool": "Read", "truncated": bad})
        for ok in (True, False):
            parse_grader(Path("t.yaml"), 0, {"type": "tool_used", "tool": "Read", "truncated": ok})

    def test_label_includes_truncated(self):
        a = Grader(type="tool_used", params={"tool": "Read", "truncated": True, "max": 0})
        b = Grader(type="tool_used", params={"tool": "Read", "max": 0})
        self.assertIn("truncated=True", a.label())
        self.assertNotEqual(a.label(), b.label())


class RoundTripTests(unittest.TestCase):
    def test_parse_serialize_grade(self):
        """パーサ → vars(ToolCall) → to_dict / from_dict（trials.jsonl・キャッシュ）→ 採点。"""
        msg = "File content (31000 tokens) exceeds maximum allowed tokens (25000)."
        parsed = ClaudeAdapter(executable=["x"]).parse(_claude("Read", msg, is_error=True))
        rec = _rec([vars(c) for c in parsed.tool_calls])
        back = TrialRecord.from_dict(json.loads(json.dumps(rec.to_dict(), ensure_ascii=False)))
        self.assertEqual((back.tool_calls[0]["result_chars"], back.tool_calls[0]["truncated"]), (len(msg), True))
        self.assertEqual(_grade(back, truncated=True, max=0)["status"], "fail")
        self.assertEqual(_grade(back, truncated=False, max=0)["status"], "pass")


class SpecFileTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.tmp = Path(self._d.name)

    def tearDown(self):
        self._d.cleanup()

    def _task(self, truncated: str, targets: str = "[claude_code, codex]") -> Path:
        t = self.tmp / "t.yaml"
        t.write_text(f"id: a\nprompt: x\ntargets: {targets}\n"
                     f"graders: [{{type: tool_used, tool: Read, truncated: {truncated}, max: 0}}]\n", encoding="utf-8")
        return t

    def test_load_task_yaml_values(self):
        self.assertIs(load_task(self._task("true")).graders[0].params["truncated"], True)
        self.assertIs(load_task(self._task("false")).graders[0].params["truncated"], False)
        for bad in ("0", "'false'", "null"):
            with self.assertRaises(SpecError, msg=bad):
                load_task(self._task(bad))

    def test_lint_warns_on_codex(self):
        cx = self.tmp / "cx.yaml"
        cx.write_text("id: c\nagent: codex\n", encoding="utf-8")
        cc = self.tmp / "cc.yaml"
        cc.write_text("id: k\nagent: claude_code\n", encoding="utf-8")
        w = "\n".join(lint([load_task(self._task("true"))], [load_profile(cx)]))
        self.assertIn("tool_used の truncated", w)
        w = "\n".join(lint([load_task(self._task("true", "[claude_code]"))], [load_profile(cc), load_profile(cx)]))
        self.assertNotIn("tool_used の truncated", w)


class ReportTests(unittest.TestCase):
    def test_tools_line(self):
        self.assertEqual(_tools_line([{"name": "Read", "truncated": False}, {"name": "Bash", "is_error": True, "truncated": False}]),
                         "Read, Bash!")
        self.assertEqual(_tools_line([{"name": "Read", "truncated": True}, {"name": "Read", "truncated": False}]),
                         "Read, Read （切り詰め 1 件）")
        # Codex（None）・旧記録（キーなし）は「確認して 0 件」と区別する
        self.assertEqual(_tools_line([{"name": "shell", "truncated": None}, {"name": "shell"}]),
                         "shell, shell （切り詰め 0 件・不明 2 件）")
        self.assertEqual(_tools_line([{"name": "Read", "truncated": True}, {"name": "x"}]), "Read, x （切り詰め 1 件・不明 1 件）")
        self.assertEqual(_tools_line([]), "")


if __name__ == "__main__":
    unittest.main()
