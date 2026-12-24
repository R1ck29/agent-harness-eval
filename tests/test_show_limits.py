"""show_limits（プロファイル、既定 off）のテスト。偽の CLI だけを使う（モデルは呼ばない）。
- off: プロンプトはタスクの prompt とバイト単位で同じ。タスク・プロファイル・判定規則のハッシュは変更前の値のまま
- on: 実際に強制している制限だけを示す（Claude Code: 制限時間・--max-turns・--max-budget-usd ／ Codex: 制限時間だけ）と時刻の目安"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from harness_eval.adapters import ClaudeAdapter, CodexAdapter  # noqa: E402
from harness_eval.cli import main  # noqa: E402
from harness_eval.soundness import Rules  # noqa: E402
from harness_eval.spec import SpecError, load_profile, load_task  # noqa: E402
from fake_env import SUFFIX  # noqa: E402

FAKE = ROOT / "tests" / "fake_agents"
PY = sys.executable
EX = ROOT / "examples"
# 変更前（show_limits・problem_report を足す前）のコードで計算した値。off のときに変わらないことを確かめる
GOLDEN = {"claude-baseline": ("f13dc562215a72b8", "a91e689b6e57092d"), "codex-baseline": ("1ac4e0b532aa70a2", "845d886fa5b6a025")}
GOLDEN_TASK = ("arithmetic-no-skill", "8b1c9100bacc6f3d")
GOLDEN_RULES = "25becf774cd20fcd"


def run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main(list(args))
    return code, buf.getvalue()


class HashCompat(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he limits hash "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_off_keeps_the_pre_change_golden_hashes(self):
        for pid, (content, harness) in GOLDEN.items():
            p = load_profile(EX / "profiles" / f"{pid}.yaml")
            self.assertFalse(p.show_limits)
            self.assertEqual((p.content_hash(), p.harness_hash()), (content, harness), pid)
        tid, th = GOLDEN_TASK
        self.assertEqual(load_task(EX / "tasks" / f"{tid}.yaml").content_hash(), th)
        self.assertEqual(Rules().hash(), GOLDEN_RULES)  # 判定規則だけのハッシュ（事前登録が照合する）

    def test_explicit_false_equals_absent_and_true_changes_only_the_profile_hash(self):
        src = (EX / "profiles" / "claude-baseline.yaml").read_text(encoding="utf-8")
        off, on = self.tmp / "off.yaml", self.tmp / "on.yaml"
        off.write_text(src + "\nshow_limits: false\n", encoding="utf-8")
        on.write_text(src + "\nshow_limits: true\n", encoding="utf-8")
        self.assertEqual(load_profile(off).content_hash(), GOLDEN["claude-baseline"][0])
        p_on = load_profile(on)
        self.assertTrue(p_on.show_limits)
        self.assertNotEqual(p_on.content_hash(), GOLDEN["claude-baseline"][0])
        self.assertNotEqual(p_on.harness_hash(), GOLDEN["claude-baseline"][1])

    def test_non_bool_is_rejected(self):
        bad = self.tmp / "bad.yaml"
        bad.write_text("id: x\nagent: codex\nshow_limits: 'yes'\n", encoding="utf-8")
        with self.assertRaises(SpecError):
            load_profile(bad)


class EnforcedLimits(unittest.TestCase):
    def test_claude_reads_the_flags_actually_passed(self):
        task = load_task(EX / "tasks" / f"{GOLDEN_TASK[0]}.yaml")  # max_turns 3・timeout 120・budget 0.5
        prof = load_profile(EX / "profiles" / "claude-baseline.yaml")
        a = ClaudeAdapter(prof, ["claude"])
        argv = a.build_cmd(task, prof, Path("w"))
        self.assertEqual(a.enforced_limits(task, argv), {"timeout_s": 120, "max_turns": 3, "max_budget_usd": 0.5})
        # extra_args で後から上書きした値（CLI は後の指定を使う）を示す
        self.assertEqual(a.enforced_limits(task, argv + ["--max-turns", "7"])["max_turns"], 7)
        task.max_budget_usd = None
        self.assertNotIn("max_budget_usd", a.enforced_limits(task, a.build_cmd(task, prof, Path("w"))))

    def test_split_and_equals_forms_are_read_in_order_and_the_last_wins(self):
        """`--max-turns 7` と `--max-turns=7`（費用も）を指定順に読み、後の値を示す（CLI が実際に使う値）。"""
        task = load_task(EX / "tasks" / f"{GOLDEN_TASK[0]}.yaml")  # max_turns 3・budget 0.5
        prof = load_profile(EX / "profiles" / "claude-baseline.yaml")
        a = ClaudeAdapter(prof, ["claude"])
        argv = a.build_cmd(task, prof, Path("w"))
        for extra, turns, budget in (
                (["--max-turns=7"], 7, 0.5),
                (["--max-turns=7", "--max-turns", "9"], 9, 0.5),
                (["--max-turns", "9", "--max-turns=7"], 7, 0.5),
                (["--max-budget-usd=2.5"], 3, 2.5),
                (["--max-budget-usd", "1", "--max-turns=4", "--max-budget-usd=0.25"], 4, 0.25),
                (["--max-turns=x"], None, 0.5)):  # 後の値が読めなければ示さない（CLI がどう扱うか分からない）
            got = a.enforced_limits(task, argv + extra)
            self.assertEqual((got.get("max_turns"), got["max_budget_usd"]), (turns, budget), extra)
        # タスクに費用がなくても、extra_args だけで費用の上限を指定できる（その値を示す）
        task.max_budget_usd = None
        self.assertEqual(a.enforced_limits(task, a.build_cmd(task, prof, Path("w")) + ["--max-budget-usd=3"])["max_budget_usd"], 3.0)

    def test_option_values_keeps_argument_order(self):
        from harness_eval.adapters import option_values
        argv = ["-c", "a=1", "--config=b=2", "--config", "c=3", "-c=d", "--max-turns", "--config"]
        self.assertEqual(option_values(argv, ("-c", "--config")), ["a=1", "b=2", "c=3"])  # 短い形の = は値に含めない・末尾の値なしは無視
        self.assertEqual(option_values(argv, ("--max-turns",)), ["--config"])  # 分離形は次の引数をそのまま値にする（CLI と同じ）

    def test_codex_shows_only_the_timeout(self):
        task = load_task(EX / "tasks" / f"{GOLDEN_TASK[0]}.yaml")
        prof = load_profile(EX / "profiles" / "codex-baseline.yaml")
        a = CodexAdapter(prof, ["codex"])
        self.assertEqual(a.enforced_limits(task, a.build_cmd(task, prof, Path("w"))), {"timeout_s": 120})


class PromptE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he limits "))
        self.prof = self.tmp / "profiles"
        self.prof.mkdir()
        for name, fake in (("claude-baseline", "fake_claude.py"), ("codex-baseline", "fake_codex.py")):
            body = (EX / "profiles" / f"{name}.yaml").read_text(encoding="utf-8")
            body += f"\nexecutable: [{json.dumps(PY)}, {json.dumps(str(FAKE / fake))}]\n" + SUFFIX
            (self.prof / f"{name}.yaml").write_text(body, encoding="utf-8")
            on = body.replace(f"id: {name}", f"id: {name.replace('baseline', 'limits')}") + "show_limits: true\n"
            (self.prof / f"{name.replace('baseline', 'limits')}.yaml").write_text(on, encoding="utf-8")
        self.task = EX / "tasks" / f"{GOLDEN_TASK[0]}.yaml"
        self.log = self.tmp / "prompts.jsonl"
        self.patch = mock.patch.dict(os.environ, {"FAKE_PROMPT_LOG": str(self.log), "FAKE_STATE_DIR": str(self.tmp)})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_eval(self, *profiles: str, task: Path | None = None) -> tuple[dict[str, str], list[dict]]:
        code, out = run_cli("run", "--tasks", str(task or self.task), "--profiles", *[str(self.prof / f"{p}.yaml") for p in profiles],
                            "--out", str(self.tmp / "out"), "--no-cache", "--no-llm")
        self.assertEqual(code, 0, out)
        run = sorted(d for d in (self.tmp / "out").iterdir() if d.is_dir())[-1]
        recs = [json.loads(line) for line in (run / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        prompts = {}
        for line in self.log.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            prompts[e["agent"]] = e["prompt"]
        self.log.unlink()
        return prompts, recs

    def test_off_sends_the_task_prompt_byte_for_byte(self):
        prompts, recs = self.run_eval("claude-baseline", "codex-baseline")
        expected = load_task(self.task).prompt
        self.assertEqual(prompts, {"claude_code": expected, "codex": expected})
        for r in recs:
            self.assertNotIn("shown_limits", r["meta"])
            self.assertTrue(r["passed"], r)

    def test_on_claude_shows_turns_budget_timeout_and_a_clock(self):
        prompts, recs = self.run_eval("claude-limits")
        p = prompts["claude_code"]
        self.assertTrue(p.startswith(load_task(self.task).prompt))
        for s in ("制限時間: 120 秒", "最大ターン数: 3", "費用の上限: $0.5", "終わっていなければ", "読める引き継ぎ"):
            self.assertIn(s, p)
        self.assert_clock(p, 120)
        self.assertEqual(recs[0]["meta"]["shown_limits"], {"timeout_s": 120, "max_turns": 3, "max_budget_usd": 0.5})
        self.assertTrue(recs[0]["passed"])  # 足した文で偽 CLI の振る舞い（採点）は変わらない

    def test_on_codex_shows_only_what_it_enforces(self):
        prompts, recs = self.run_eval("codex-limits")
        p = prompts["codex"]
        self.assertIn("制限時間: 120 秒", p)
        for s in ("最大ターン数", "費用の上限", "トークン"):
            self.assertNotIn(s, p)  # Codex に渡していない制限・残りトークンは示さない
        self.assert_clock(p, 120)
        self.assertEqual(recs[0]["meta"]["shown_limits"], {"timeout_s": 120})

    def test_claude_without_a_budget_does_not_show_one(self):
        task = self.tmp / "nocap.yaml"
        task.write_text("id: nocap\nprompt: 17 × 23 は？\nlimits: {timeout_s: 90}\ngraders: [{type: regex, pattern: '391'}]\n",
                        encoding="utf-8")
        prompts, recs = self.run_eval("claude-limits", task=task)
        self.assertNotIn("費用の上限", prompts["claude_code"])
        self.assertIn("最大ターン数: 20", prompts["claude_code"])
        self.assertEqual(recs[0]["meta"]["shown_limits"], {"timeout_s": 90, "max_turns": 20})

    def test_shown_limits_survive_an_early_return_on_log_overflow(self):
        """ログが解析上限を超えて早く戻っても、プロンプトに示した上限は記録に残る（渡した時点で記録する）。"""
        with mock.patch("harness_eval.runner._SOLVER_LOG_LIMIT", 1):
            _, recs = self.run_eval("claude-limits", "claude-baseline")
        by = {r["profile_id"]: r for r in recs}
        self.assertEqual(by["claude-limits"]["error"]["type"], "log_overflow")
        self.assertEqual(by["claude-limits"]["meta"]["shown_limits"], {"timeout_s": 120, "max_turns": 3, "max_budget_usd": 0.5})
        self.assertEqual(by["claude-baseline"]["error"]["type"], "log_overflow")
        self.assertNotIn("shown_limits", by["claude-baseline"]["meta"])  # off は記録に何も足さない

    def assert_clock(self, prompt: str, timeout_s: int) -> None:
        m = re.search(r"開始 (\S+Z) ／ 締め切り (\S+Z)", prompt)
        self.assertIsNotNone(m, prompt)
        start, end = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in m.groups())
        self.assertEqual((end - start).total_seconds(), timeout_s)


if __name__ == "__main__":
    unittest.main()
