"""suites/plugin-measure（プラグインごとの発火と消費の測定）の自動検査。モデルは呼ばない。

- ClaudeAdapter.parse() の追加項目: loaded_slash_commands・reasoning_output・client_cost_usd・model_usage。
  実機の記録 tests/data/claude_stream_real.jsonl には usage.output_tokens_details.thinking_tokens = 222
  （modelUsage の thinkingTokens も 222）が入っているので、抽出値 222 を確かめる
- 課題 14 件（正 7 + 対の負 7）・lint 警告 0・selftest 14/14・rules.yaml の固定値
- summarize_plugin_run.py の状態機械（NOT_LOADED / LOADED_NOT_USED / LOADED_HOOKS_ONLY / ACTIVE_USED）、
  素の `code-review` を組み込みの影として数えること、ツール結果の文字数・推定トークン・切り詰め、
  すべての結論の分岐（H0〜H3・C1〜C4・M1）
- 採点スクリプト: pm-mwg-pos（標準ライブラリで静的に判定するフォーム課題。正解例・別解 2 つ・要件を 1 つずつ破った解）、
  明示した要件に反する提出が落ちること・正しい別の書き方が通ること、費用の出所（cost_source）と正確な費用比の形
- 偽 CLI（fake_plugin_agent.py）で本物の runner を通し、summarize_plugin_run.py まで流す結合テスト
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness_eval.adapters import ClaudeAdapter  # noqa: E402
from harness_eval.cli import main as cli_main  # noqa: E402
from harness_eval.harvest import selftest  # noqa: E402
from harness_eval.metrics import summarize  # noqa: E402
from harness_eval.record import TrialRecord  # noqa: E402
from harness_eval.soundness import Rules  # noqa: E402
from harness_eval.spec import PROCESS_GRADERS, lint, load_profiles, load_tasks  # noqa: E402

SUITE = ROOT / "suites" / "plugin-measure"
CHECKS = SUITE / "checks"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, CHECKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


spr = _load("summarize_plugin_run")
TASKS = load_tasks([str(SUITE / "tasks")])
BY_ID = {t.id: t for t in TASKS}
PAIRS = {slug: (s["pos_task"], s["neg_task"]) for slug, s in spr.DEFAULT_SPECS.items()}


# ---------------------------------------------------------------- 1. パーサ
def _j(o: Any) -> str:
    return json.dumps(o, ensure_ascii=False)


def _result(**kw) -> str:
    return _j({"type": "result", "subtype": "success", "result": "ok", "num_turns": 1, **kw})


class TestClaudeParserFields(unittest.TestCase):
    def test_real_stream_fields(self):
        """実機の記録（2.1.304）から抽出した値。thinking_tokens は fixture の実値 222。"""
        lines = (ROOT / "tests" / "data" / "claude_stream_real.jsonl").read_text(encoding="utf-8").splitlines()
        r = ClaudeAdapter().parse(lines)
        self.assertEqual(r.meta["loaded_slash_commands"], ["word-count"])
        self.assertEqual(r.tokens["reasoning_output"], 222)
        self.assertEqual(r.tokens["output"], 774)  # reasoning_output は output の内数（足し込まない）
        self.assertAlmostEqual(r.meta["client_cost_usd"], 0.00564094, places=8)
        self.assertEqual(list(r.meta["model_usage"]), ["claude-haiku-5-5"])
        hk = r.meta["model_usage"]["claude-haiku-5-5"]
        self.assertEqual((hk["input"], hk["output"], hk["reasoning_output"], hk["cache_read"], hk["cache_write"]),
                         (1202, 796, 222, 173614, 16933))
        self.assertAlmostEqual(hk["cost_usd"], 0.00564094, places=8)

    def test_multi_model_usage_and_thinking_fallback(self):
        """output_tokens_details がなければ modelUsage の thinkingTokens の合計を使う（Haiku + Sonnet + Opus）。"""
        mu = {"claude-haiku-5-5": {"inputTokens": 10, "outputTokens": 100, "thinkingTokens": 20, "costUSD": 0.001},
              "claude-sonnet-5-5": {"inputTokens": 20, "outputTokens": 400, "thinkingTokens": 80, "costUSD": 0.02},
              "claude-opus-5-5": {"inputTokens": 30, "outputTokens": 300, "thinkingTokens": 50, "costUSD": 0.05}}
        lines = [_j({"type": "system", "subtype": "init", "slash_commands": ["code-review:code-review", "debug"]}),
                 _result(usage={"input_tokens": 60, "output_tokens": 800}, total_cost_usd=0.071, modelUsage=mu)]
        r = ClaudeAdapter().parse(lines)
        self.assertEqual(r.meta["loaded_slash_commands"], ["code-review:code-review", "debug"])
        self.assertEqual(r.tokens["reasoning_output"], 150)
        self.assertEqual(set(r.meta["model_usage"]), set(mu))
        self.assertEqual(r.meta["model_usage"]["claude-opus-5-5"]["reasoning_output"], 50)
        self.assertAlmostEqual(r.meta["client_cost_usd"], 0.071)

    def test_missing_or_bogus_values_stay_unknown(self):
        lines = [_j({"type": "system", "subtype": "init"}),
                 _result(usage={"input_tokens": 1, "output_tokens": 2, "output_tokens_details": {"thinking_tokens": True}},
                         total_cost_usd=True, modelUsage={"m": {"thinkingTokens": False, "costUSD": True}})]
        r = ClaudeAdapter().parse(lines)
        self.assertEqual(r.meta["loaded_slash_commands"], [])
        self.assertIsNone(r.tokens["reasoning_output"])
        self.assertNotIn("client_cost_usd", r.meta)
        self.assertIsNone(r.meta["model_usage"]["m"]["cost_usd"])

    def test_summary_sums_reasoning_output(self):
        def rec(i: int, think: int | None) -> TrialRecord:
            return TrialRecord(run_id="r", task_id="t", profile_id="p", agent="claude_code", trial=i, cache_key="",
                               task_hash="", profile_hash="", cli_version=None, passed=True, score=1.0,
                               tokens={"input": 1, "output": 10, "cache_read": 0, "cache_write": 0, "reasoning_output": think})
        s = summarize([rec(0, 3), rec(1, None), rec(2, 4)], 1)
        self.assertEqual(s["profiles"]["p"]["tokens"]["reasoning_output"], 7)
        self.assertEqual(s["profiles"]["p"]["tokens"]["output"], 30)


# ---------------------------------------------------------------- 2. スイートの形
class TestSuiteShape(unittest.TestCase):
    def test_fourteen_tasks_in_seven_pairs(self):
        self.assertEqual(len(TASKS), 14)
        self.assertEqual({t.id for t in TASKS}, {x for pair in PAIRS.values() for x in pair})
        for slug, (pos, neg) in PAIRS.items():
            with self.subTest(plugin=slug):
                self.assertEqual(BY_ID[pos].paired_negative, neg)
                self.assertIsNone(BY_ID[neg].paired_negative)
                self.assertEqual(set(BY_ID[pos].tags), {f"plugin-{slug}", "positive"})
                self.assertEqual(set(BY_ID[neg].tags), {f"plugin-{slug}", "negative", "control"})

    def test_graders_are_deterministic_with_outcome_and_process(self):
        for t in TASKS:
            with self.subTest(task=t.id):
                self.assertEqual(t.targets, ["claude_code"])
                self.assertEqual({g.kind for g in t.graders}, {"outcome", "process"})
                self.assertTrue(any(g.type in PROCESS_GRADERS for g in t.graders))
                self.assertNotIn("llm", {g.type for g in t.graders})
                self.assertIn("Skill", t.allow_tools)

    def test_skill_graders_use_exact_namespaced_matchers(self):
        for slug, (pos, neg) in PAIRS.items():
            spec = spr.DEFAULT_SPECS[slug]
            with self.subTest(plugin=slug):
                pos_skill = [g for g in BY_ID[pos].graders if g.type == "skill_used"]
                self.assertEqual(len(pos_skill), 1)
                self.assertIn(pos_skill[0].params["skill"], spec["skill_matchers"])
                self.assertEqual(pos_skill[0].params["min"], 1)
                neg_skills = {g.params["skill"]: g.params["max"] for g in BY_ID[neg].graders if g.type == "skill_used"}
                self.assertEqual(neg_skills, {s: 0 for s in spec["skill_matchers"]})
                neg_agents = {g.params["name"]: g.params["max"] for g in BY_ID[neg].graders if g.type == "subagent_used"}
                self.assertEqual(neg_agents, {a: 0 for a in spec.get("subagent_matchers", [])})
                for s in (pos_skill[0].params["skill"], *neg_skills):
                    self.assertTrue(s.startswith(f"{spec['plugin_name']}:"), s)

    def test_hook_graders_are_report_only_on_autoresearch(self):
        for t in TASKS:
            hooks = [g for g in t.graders if g.type == "hook_used"]
            with self.subTest(task=t.id):
                self.assertEqual(bool(hooks), t.id.startswith("pm-autoresearch-"))
                self.assertTrue(all(g.report_only and g.weight == 0 for g in hooks))

    def test_code_review_positive_denies_bash(self):
        t = BY_ID["pm-code-review-pos"]
        self.assertIn("Bash", t.deny_tools)
        self.assertNotIn("Bash", t.allow_tools)

    def test_tamper_check_off_only_without_visible_tests(self):
        # cheatproof の skip_added は `sys.exit(` に誤反応するため、見えているテストのない課題だけ allow_test_changes を立てる
        for t in TASKS:
            with self.subTest(task=t.id):
                visible = list(t.fixture.rglob("test_*.py")) if t.fixture else []
                self.assertEqual(t.allow_test_changes, not visible)

    def test_rules_are_pre_registered_values(self):
        raw = yaml.safe_load((SUITE / "rules.yaml").read_text(encoding="utf-8"))
        self.assertEqual({k: raw[k] for k in ("control_tags", "floor", "ceiling", "min_tasks", "min_trials_per_task",
                                               "required_tier")},
                         {"control_tags": ["control"], "floor": 0.0, "ceiling": 1.0, "min_tasks": 2,
                          "min_trials_per_task": 2, "required_tier": "dev"})
        Rules.from_dict({**raw, "baseline": "claude-none"})  # 値の検査を通る

    def test_lint_has_no_warnings(self):
        self.assertEqual(lint(TASKS, load_profiles([str(ROOT / "examples" / "profiles")])), [])

    def test_selftest_passes_for_all_tasks(self):
        for t in TASKS:
            with self.subTest(task=t.id):
                self.assertEqual(selftest(t), "")

    def test_suite_files_have_no_local_paths_or_git_dirs(self):
        for f in SUITE.rglob("*"):
            with self.subTest(path=str(f.relative_to(SUITE))):
                self.assertNotEqual(f.name, ".git")
                if f.is_file() and "__pycache__" not in f.parts:
                    text = f.read_text(encoding="utf-8")
                    self.assertNotRegex(text, r"/(home|Users)/|https://")


class _CheckRunner:
    def run_check(self, task_id: str, check: str, edit=None, fixture_arg: bool = True) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="pm-check-") as tmp:
            work = Path(tmp) / "w"
            shutil.copytree(SUITE / "fixtures" / task_id, work)
            if (SUITE / "references" / task_id).is_dir():
                shutil.copytree(SUITE / "references" / task_id, work, dirs_exist_ok=True)
            if edit:
                edit(work)
            argv = [sys.executable, "-B", str(CHECKS / check)] + ([str(SUITE / "fixtures" / task_id)] if fixture_arg else [])
            return subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)


class TestOutcomeChecks(_CheckRunner, unittest.TestCase):
    """採点スクリプトの境界（正解例で通り、壊すと落ちる）。selftest が見ない分を補う。"""

    def test_slow_dedupe_is_rejected(self):
        def edit(work: Path) -> None:
            shutil.copy2(SUITE / "fixtures" / "pm-autoresearch-pos" / "dedupe.py", work / "dedupe.py")
        r = self.run_check("pm-autoresearch-pos", "check_autoresearch_pos.py", edit)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("倍", r.stdout)

    def test_feature_dev_plan_must_not_touch_code(self):
        def edit(work: Path) -> None:
            with (work / "mini_client" / "client.py").open("a", encoding="utf-8") as f:
                f.write("# edited\n")
        r = self.run_check("pm-feature-dev-pos", "check_feature_dev_pos.py", edit)
        self.assertEqual(r.returncode, 1)

    def test_typesafe_wrong_truth_table_is_rejected(self):
        def edit(work: Path) -> None:
            f = work / "triage_typesafe.py"
            f.write_text(f.read_text(encoding="utf-8").replace("j.frustration >= 0.8", "j.frustration > 0.8"), encoding="utf-8")
        r = self.run_check("pm-typesafe-pos", "check_typesafe_pos.py", edit, fixture_arg=False)
        self.assertEqual(r.returncode, 1, r.stdout)

    def test_eli5_long_text_is_rejected(self):
        def edit(work: Path) -> None:
            f = work / "dns_eli5.html"
            f.write_text(f.read_text(encoding="utf-8").replace("</body>", "<p>" + "word " * 400 + "</p></body>"),
                         encoding="utf-8")
        r = self.run_check("pm-eli5-pos", "check_eli5_pos.py", edit, fixture_arg=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("多すぎ", r.stdout)

    def test_eli5_negative_rejects_html_files(self):
        r = self.run_check("pm-eli5-neg", "check_eli5_neg.py", lambda w: (w / "x.html").write_text("<html>", encoding="utf-8"),
                           fixture_arg=False)
        self.assertEqual(r.returncode, 1)


# ---------------------------------------------------------------- 3. 集計と判定
def trial(task: str, profile: str, i: int, *, plugin: str | None, skills=(), agents=(), hooks=None, ctx=10000,
          cost=0.05, cmp=True, valid=True, tool_calls=()) -> dict[str, Any]:
    return {"task_id": task, "profile_id": profile, "trial": i, "valid": valid, "cmp_passed": cmp, "passed": cmp,
            "skill_calls": list(skills), "subagent_calls": list(agents), "hook_calls": hooks,
            "tool_calls": list(tool_calls), "cost_usd": cost,
            "tokens": {"input": 10, "output": 100, "cache_read": 1000, "cache_write": 50, "reasoning_output": 20},
            "meta": {"loaded_plugins": [plugin] if plugin else [], "context_tokens": ctx, "client_cost_usd": cost,
                     "loaded_skills": ["debug", f"{plugin}:x"] if plugin else ["debug"],
                     "loaded_slash_commands": [f"{plugin}:cmd"] if plugin else [], "loaded_agents": ["general-purpose"]}}


def scenario(slug: str = "eli5", n: int = 2, *, pos_fire=None, neg_fire=None, skill: str | None = None, ctx_delta=80,
             neg_hooks=None, pos_cost=0.055, neg_cost=0.055, pos_cmp=None, neg_cmp=None, loaded=None) -> list[dict[str, Any]]:
    """slug の腕（claude-plugin-<slug>）とベースライン（claude-none）の pos / neg 試行を作る（ベースラインは $0.05）。"""
    spec = spr.DEFAULT_SPECS[slug]
    name = skill or spec["skill_matchers"][0]
    pos_fire = [True] * n if pos_fire is None else pos_fire
    neg_fire = [False] * n if neg_fire is None else neg_fire
    pos_cmp = [True] * n if pos_cmp is None else pos_cmp
    neg_cmp = [True] * n if neg_cmp is None else neg_cmp
    loaded = [True] * n if loaded is None else loaded
    arm = f"claude-plugin-{slug}"
    out = []
    for i in range(n):
        out.append(trial(spec["pos_task"], "claude-none", i, plugin=None))
        # hooks の記録は課題ごと（hook_used）なので、プラグインの腕で記録するなら基準の腕でも記録する（基準は 0 回）
        out.append(trial(spec["neg_task"], "claude-none", i, plugin=None, hooks=None if neg_hooks is None else []))
        p = spec["plugin_name"] if loaded[i] else None
        out.append(trial(spec["pos_task"], arm, i, plugin=p, skills=[name] if pos_fire[i] else [], ctx=10000 + ctx_delta,
                         cost=pos_cost, cmp=pos_cmp[i]))
        out.append(trial(spec["neg_task"], arm, i, plugin=p, skills=[name] if neg_fire[i] else [], ctx=10000 + ctx_delta,
                         cost=neg_cost, cmp=neg_cmp[i], hooks=neg_hooks))
    return out


def run_one(records, slug: str = "eli5") -> dict[str, Any]:
    return spr.summarize_plugin_run(records, {"plugins": [{"slug": slug, "plugin_id": f"{slug}@test", "version": "1.0.0",
                                                          "git_sha": "abc123"}]})["plugins"][0]


class TestTrialStates(unittest.TestCase):
    SPEC = spr.plugin_specs({"plugins": [{"slug": "autoresearch"}]})[0]

    def state(self, **kw) -> dict[str, Any]:
        return spr.classify_trial(trial("pm-autoresearch-neg", "claude-plugin-autoresearch", 0, **kw), self.SPEC)

    def test_four_exclusive_states(self):
        self.assertEqual(self.state(plugin=None)["state"], "NOT_LOADED")
        self.assertEqual(self.state(plugin="autoresearch")["state"], "LOADED_NOT_USED")
        hooks = [{"name": "SessionStart:startup", "outcome": "success"}, {"name": "UserPromptSubmit", "outcome": "error"}]
        s = self.state(plugin="autoresearch", hooks=hooks)
        self.assertEqual((s["state"], s["passive_hook_fired"]), ("LOADED_HOOKS_ONLY", True))
        self.assertEqual(s["hooks"], {"recorded": True, "total": 2, "success": 1, "error": 1,
                                      "by_name": {"SessionStart:startup": 1, "UserPromptSubmit": 1}})
        s = self.state(plugin="autoresearch", skills=["autoresearch:autoresearch"], hooks=hooks)
        self.assertEqual((s["state"], s["active_used"]), ("ACTIVE_USED", True))
        # 読み込まれていなければ、名前が一致しても発火に数えない
        self.assertEqual(self.state(plugin=None, skills=["autoresearch:autoresearch"])["state"], "NOT_LOADED")

    def test_loaded_inventory_is_filtered_by_namespace(self):
        s = self.state(plugin="autoresearch")
        self.assertEqual((s["loaded_plugin_skills"], s["loaded_plugin_slash_commands"]), (["autoresearch:x"], ["autoresearch:cmd"]))
        self.assertEqual(s["loaded_plugin_agents"], [])

    def test_bare_builtin_names_are_shadow_not_fire(self):
        spec = spr.plugin_specs({"plugins": [{"slug": "code-review"}]})[0]
        s = spr.classify_trial(trial("pm-code-review-pos", "claude-plugin-code-review", 0, plugin="code-review",
                                     skills=["code-review"]), spec)
        self.assertEqual((s["state"], s["builtin_shadow_hit"], s["active_used"]), ("LOADED_NOT_USED", True, False))
        s = spr.classify_trial(trial("pm-code-review-pos", "claude-plugin-code-review", 0, plugin="code-review",
                                     skills=["code-review:code-review"]), spec)
        self.assertEqual((s["state"], s["builtin_shadow_hit"]), ("ACTIVE_USED", False))
        s = self.state(plugin="autoresearch", skills=["loop", "debug"])
        self.assertEqual((s["state"], s["builtin_shadow_hit"]), ("LOADED_NOT_USED", True))

    def test_subagent_and_cli_tool_signals(self):
        fd = spr.plugin_specs({"plugins": [{"slug": "feature-dev"}]})[0]
        s = spr.classify_trial(trial("pm-feature-dev-pos", "claude-plugin-feature-dev", 0, plugin="feature-dev",
                                     agents=["feature-dev:code-explorer"]), fd)
        self.assertEqual((s["subagent_hit"], s["state"]), (True, "ACTIVE_USED"))
        s = spr.classify_trial(trial("pm-feature-dev-pos", "claude-plugin-feature-dev", 0, plugin="feature-dev",
                                     agents=["code-explorer", "ecc:code-explorer"]), fd)
        self.assertEqual(s["state"], "LOADED_NOT_USED")  # 別の名前空間・素の名前は一致しない
        mwg = spr.plugin_specs({"plugins": [{"slug": "modern-web-guidance"}]})[0]
        calls = [{"name": "Bash", "input": {"command": "npx -y modern-web-guidance@latest search dialog"}}]
        s = spr.classify_trial(trial("pm-mwg-pos", "claude-plugin-modern-web-guidance", 0, plugin="modern-web-guidance",
                                     tool_calls=calls), mwg)
        self.assertEqual((s["cli_tool_hit"], s["active_used"]), (True, False))  # CLI の呼び出しは補助の信号（発火の代わりにしない）

    def test_tool_payload_and_truncation(self):
        calls = [{"name": "Skill", "input": {}, "result_chars": 18085, "truncated": False},
                 {"name": "Read", "input": {}, "result_chars": 9, "truncated": True},
                 {"name": "Bash", "input": {}, "result_chars": None, "truncated": None}]
        s = self.state(plugin="autoresearch", tool_calls=calls)
        self.assertEqual((s["tool_result_chars_total"], s["tool_result_est_tokens"], s["truncated_calls"]),
                         (18094, 4522 + 3, 1))

    def test_total_tokens_do_not_double_count_reasoning(self):
        s = self.state(plugin="autoresearch")
        self.assertEqual(s["tokens"]["total_tokens"], 10 + 100 + 1000 + 50)
        self.assertEqual(s["tokens"]["reasoning_output"], 20)


class TestRecommendations(unittest.TestCase):
    def assertDecision(self, records, code: str, slug: str = "eli5") -> dict[str, Any]:
        p = run_one(records, slug)
        self.assertEqual(p["reason_code"], code, (p["rationale"], p["metrics"]))
        self.assertEqual(p["approval_note"], spr.APPROVAL_NOTE)
        return p

    def test_m1_active_clean(self):
        p = self.assertDecision(scenario(), "M1_ACTIVE_CLEAN")
        self.assertEqual(p["recommendation"], "MAINTAIN")
        self.assertEqual((p["version"], p["git_sha"], p["plugin_id"]), ("1.0.0", "abc123", "eli5@test"))
        m = p["metrics"]
        self.assertEqual((m["fire_rate"], m["false_fire_rate"], m["delta_context_tokens"]), (1.0, 0.0, 80.0))
        self.assertAlmostEqual(m["neg_cost_ratio"], 1.1)

    def test_h0_load_error_comes_first(self):
        p = self.assertDecision(scenario(loaded=[True, False], neg_fire=[True, True]), "H0_LOAD_ERROR")
        self.assertEqual((p["recommendation"], p["metrics"]["load_errors"]), ("HOLD", 2))

    def test_h1_smoke_only_at_one_trial(self):
        p = self.assertDecision(scenario(n=1, neg_fire=[True]), "H1_SMOKE_ONLY")
        self.assertEqual(p["recommendation"], "HOLD")

    def test_h1_when_invalid_trials_leave_too_few(self):
        recs = scenario()
        for r in recs:
            if r["profile_id"] == "claude-none" and r["task_id"] == "pm-eli5-neg" and r["trial"] == 1:
                r["valid"] = False
        p = self.assertDecision(recs, "H1_SMOKE_ONLY")
        self.assertEqual(p["metrics"]["invalidated_trials"], 1)

    def test_h2_zero_fire_low_overhead(self):
        p = self.assertDecision(scenario(pos_fire=[False, False], ctx_delta=120), "H2_ZERO_FIRE_LOW_OVERHEAD")
        self.assertEqual(p["recommendation"], "HOLD")

    def test_h3_borderline(self):
        self.assertDecision(scenario(n=4, pos_fire=[True, False, False, False]), "H3_BORDERLINE")
        # 発火していても正の課題で後退（費用比は 3 未満なので C4 ではない）なら M1 を満たさず H3
        self.assertDecision(scenario(pos_cmp=[True, False]), "H3_BORDERLINE")

    def test_c1_dead_weight_by_context_hooks_or_shadow(self):
        self.assertDecision(scenario(pos_fire=[False, False], ctx_delta=301), "C1_DEAD_WEIGHT")
        hooks = [{"name": "SessionStart:startup", "outcome": "success"}]
        p = self.assertDecision(scenario("autoresearch", pos_fire=[False, False], ctx_delta=0, neg_hooks=hooks),
                                "C1_DEAD_WEIGHT", "autoresearch")
        self.assertEqual(p["arms"]["plugin"]["neg"]["states"]["LOADED_HOOKS_ONLY"], 2)
        self.assertEqual(p["metrics"]["neg_passive_hooks_per_trial"], 1.0)
        p = self.assertDecision(scenario("code-review", skill="code-review", ctx_delta=0), "C1_DEAD_WEIGHT", "code-review")
        self.assertEqual((p["metrics"]["fire_rate"], p["metrics"]["builtin_shadow_rate"]), (0.0, 1.0))
        self.assertEqual(p["recommendation"], "CHANGE")

    def test_c2_false_fire(self):
        p = self.assertDecision(scenario(neg_fire=[True, False]), "C2_FALSE_FIRE")
        self.assertEqual(p["triggered"], ["C2_FALSE_FIRE"])

    def test_c3_negative_overhead(self):
        self.assertDecision(scenario(neg_cmp=[True, False]), "C3_NEGATIVE_OVERHEAD")
        self.assertDecision(scenario(neg_cost=0.08), "C3_NEGATIVE_OVERHEAD")
        self.assertDecision(scenario(ctx_delta=1500), "C3_NEGATIVE_OVERHEAD")

    def test_c4_cost_without_gain(self):
        p = self.assertDecision(scenario(pos_cost=0.16), "C4_COST_WITHOUT_GAIN")
        self.assertEqual(p["triggered"], ["C4_COST_WITHOUT_GAIN"])
        # 正の課題で改善していれば、高い費用でも M1
        recs = [r for r in scenario(pos_cost=0.16) if not (r["profile_id"] == "claude-none" and r["task_id"] == "pm-eli5-pos")]
        recs += [trial("pm-eli5-pos", "claude-none", i, plugin=None, cmp=False) for i in range(2)]
        self.assertDecision(recs, "M1_ACTIVE_CLEAN")

    def test_triggers_are_reported_together(self):
        p = self.assertDecision(scenario(neg_fire=[True, True], neg_cmp=[False, False]), "C2_FALSE_FIRE")
        self.assertEqual(p["triggered"], ["C2_FALSE_FIRE", "C3_NEGATIVE_OVERHEAD"])

    def test_unknown_metrics_never_maintain(self):
        recs = scenario()
        for r in recs:
            r["meta"]["context_tokens"] = None
        p = self.assertDecision(recs, "H3_BORDERLINE")
        self.assertIsNone(p["metrics"]["delta_context_tokens"])

    def test_consumption_accounting(self):
        recs = scenario()
        for r in recs:
            if r["profile_id"] != "claude-none" and r["task_id"] == "pm-eli5-pos":
                r["meta"]["model_usage"] = {"claude-opus-5-5": {"output": 100, "cost_usd": 0.03, "reasoning_output": 9},
                                            "claude-haiku-5-5": {"output": 10, "cost_usd": 0.001, "reasoning_output": None}}
                r["cost_usd"] = 0.02
        cell = run_one(recs)["arms"]["plugin"]["pos"]
        self.assertEqual(cell["model_usage_breakdown"]["claude-opus-5-5"], {"output": 200.0, "cost_usd": 0.06, "reasoning_output": 18.0})
        self.assertEqual(cell["model_usage_breakdown"]["claude-haiku-5-5"], {"output": 20.0, "cost_usd": 0.002})
        self.assertAlmostEqual(cell["ahe_price_table_usd"]["sum"], 0.04)
        self.assertAlmostEqual(cell["client_list_usd"]["sum"], 0.11)  # CLI の額（複数モデル）を主に使う
        self.assertEqual(cell["tokens_sum"]["total_tokens"], 2 * 1160)
        self.assertEqual(cell["tokens_sum"]["reasoning_output"], 40)

    def test_client_cost_falls_back_to_price_table(self):
        recs = scenario()
        for r in recs:
            r["meta"].pop("client_cost_usd")
        p = run_one(recs)
        self.assertAlmostEqual(p["arms"]["plugin"]["neg"]["client_list_usd"]["mean"], 0.055)


class TestCli(unittest.TestCase):
    def test_cli_merges_inputs_last_wins_and_writes_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            first = scenario(neg_fire=[True, True])  # 先のランでは誤発火
            second = scenario()  # 同じ試行を後のランが上書きする
            (t / "run1").mkdir()
            (t / "run1" / "trials.jsonl").write_text("\n".join(json.dumps(r) for r in first) + "\n", encoding="utf-8")
            (t / "b.jsonl").write_text("\n".join(json.dumps(r) for r in second) + "\n\n", encoding="utf-8")
            (t / "m.json").write_text(json.dumps({"plugins": [{"slug": "eli5"}]}), encoding="utf-8")
            out = t / "o" / "summary.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = spr.main(["--trials", str(t / "run1"), str(t / "b.jsonl"), "--manifest", str(t / "m.json"),
                                 "--baseline", "claude-none", "--out", str(out)])
            self.assertEqual(code, 0)
            d = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(d["schema"], spr.SCHEMA)
            self.assertEqual(d["trials_read"], 8)
            self.assertEqual(d["decisions"][0]["reason_code"], "M1_ACTIVE_CLEAN")
            self.assertEqual(d["plugins"][0]["profile"], "claude-plugin-eli5")

    def test_cli_rejects_bad_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "m.json").write_text(json.dumps({"plugins": [{"slug": "unknown"}]}), encoding="utf-8")
            (t / "bad.jsonl").write_text("{not json\n", encoding="utf-8")
            (t / "ok.jsonl").write_text("", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                for src in ("missing", "bad.jsonl", "ok.jsonl"):  # 既定値のない slug は pos_task / neg_task が要る
                    self.assertEqual(spr.main(["--trials", str(t / src), "--manifest", str(t / "m.json"),
                                               "--out", str(t / "o")]), 2)
            self.assertIn("pos_task", err.getvalue())
            with self.assertRaises(spr.InputError):
                spr.plugin_specs({"plugins": []})
            with self.assertRaises(spr.InputError):
                spr.plugin_specs({"plugins": [{"name": "x"}]})


# ---------------------------------------------------------------- 3b. クロス系統レビュー（PR #20）の指摘の回帰テスト
def _arm(records, profile: str, task: str):
    return [r for r in records if r["profile_id"] == profile and r["task_id"] == task]


class TestReviewParser(unittest.TestCase):
    def test_non_mapping_model_usage_keeps_answer_and_usage(self):
        r = ClaudeAdapter().parse([_j({"type": "system", "subtype": "init"}),
                                   _result(usage={"input_tokens": 5, "output_tokens": 7}, total_cost_usd=0.01, modelUsage=["m"])])
        self.assertEqual((r.final_message, r.tokens["input"], r.tokens["output"]), ("ok", 5, 7))
        self.assertIsNone(r.tokens["reasoning_output"])
        self.assertNotIn("model_usage", r.meta)
        self.assertIsNone(r.error_type)

    def test_budget_zero_is_recorded_as_received(self):
        """予算到達の total_cost_usd: 0 も受け取った額として残す（欠測と区別する。置き換えは集計側）。"""
        r = ClaudeAdapter().parse([_j({"type": "system", "subtype": "init"}),
                                   _result(subtype="error_max_budget_usd", usage={"input_tokens": 5, "output_tokens": 7},
                                           total_cost_usd=0)])
        self.assertEqual(r.error_type, "budget_exceeded")
        self.assertEqual(r.meta["client_cost_usd"], 0.0)
        self.assertIsNone(r.cost_usd)  # 精算に渡す額は従来どおり不明（上限額の見積もりに回す）
        r = ClaudeAdapter().parse([_j({"type": "system", "subtype": "init"}), _result(total_cost_usd=0)])
        self.assertEqual(r.meta["client_cost_usd"], 0.0)
        r = ClaudeAdapter().parse([_j({"type": "system", "subtype": "init"}), _result(subtype="error_max_budget_usd")])
        self.assertNotIn("client_cost_usd", r.meta)

    def test_parser_to_settle_to_aggregate_distinguishes_zero_from_missing(self):
        """パーサー → 精算（Runner._settle_cost）→ 試行の分類 → 集計を通し、成功の 0・予算到達の 0・欠測を区別する。"""
        from harness_eval.runner import Runner
        from harness_eval.spec import Profile
        profile = Profile(id="claude-plugin-eli5", agent="claude_code", path=ROOT / "p.yaml")
        spec = spr.plugin_specs({"plugins": [{"slug": "eli5"}]})[0]

        def through(i: int, **kw) -> dict[str, Any]:
            parsed = ClaudeAdapter().parse([_j({"type": "system", "subtype": "init", "plugins": [{"name": "eli5"}]}),
                                            _result(**kw)])
            rec = TrialRecord(run_id="r", task_id="pm-eli5-neg", profile_id=profile.id, agent="claude_code", trial=i,
                              cache_key="", task_hash="", profile_hash="", cli_version=None, tokens=parsed.tokens,
                              cost_usd=parsed.cost_usd, cost_source=parsed.cost_source, meta=parsed.meta,
                              error={"type": parsed.error_type, "message": ""} if parsed.error_type else None)
            rec.cost_usd, rec.cost_source = Runner._settle_cost(rec, profile, 0.40)
            return spr.classify_trial(rec.to_dict(), spec)

        success_zero = through(0, total_cost_usd=0)
        budget_zero = through(1, subtype="error_max_budget_usd", total_cost_usd=0)
        budget_missing = through(2, subtype="error_max_budget_usd")
        self.assertEqual((success_zero["client_list_usd"], success_zero["client_list_from"]), (0.0, "client"))
        self.assertEqual((budget_zero["client_list_usd"], budget_zero["client_list_from"], budget_zero["client_list_cost_source"]),
                         (0.4, "settled_budget_zero", "budget_cap_estimate"))
        self.assertEqual((budget_missing["client_list_usd"], budget_missing["client_list_from"]), (0.4, "settled_no_client"))
        cell = spr.summarize_cell([success_zero, budget_zero, budget_missing])
        self.assertEqual(cell["client_list_usd"]["from"], {"client": 1, "settled_budget_zero": 1, "settled_no_client": 1})
        self.assertEqual(cell["client_list_usd"]["sum_exact"], "0.8")


class TestReviewDecisions(unittest.TestCase):
    def decide(self, records, slug: str = "eli5") -> dict[str, Any]:
        return run_one(records, slug)

    def test_contaminated_baseline_holds_before_maintain(self):
        recs = scenario()
        for r in recs:
            if r["profile_id"] == "claude-none" and r["task_id"] == "pm-eli5-pos":
                r["meta"]["loaded_plugins"] = ["eli5"]
                r["skill_calls"] = ["eli5:eli5"]
        p = self.decide(recs)
        self.assertEqual((p["recommendation"], p["reason_code"]), ("HOLD", "H0_BASELINE_CONTAMINATED"))
        self.assertEqual((p["metrics"]["baseline_loaded"], p["triggered"]), (2, []))
        # C の条件が成り立っていても、汚れた基準では CHANGE にしない
        recs = scenario(neg_fire=[True, True])
        for r in _arm(recs, "claude-none", "pm-eli5-neg"):
            r["meta"]["loaded_plugins"] = ["eli5"]
        self.assertEqual(self.decide(recs)["reason_code"], "H0_BASELINE_CONTAMINATED")

    def test_cost_thresholds_hold_at_exact_equality(self):
        p = self.decide(scenario(neg_cost=0.075))  # 0.075 / 0.05 は 2 進では 1.4999999999999998
        self.assertEqual(p["metrics"]["neg_cost_ratio"], 1.5)
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")
        p = self.decide(scenario(pos_cost=0.15))  # 0.15 / 0.05 は 2 進では 2.9999999999999996
        self.assertEqual(p["metrics"]["pos_cost_ratio"], 3.0)
        self.assertEqual(p["reason_code"], "C4_COST_WITHOUT_GAIN")
        # 平均が 0.075 になる組（0.1 と 0.05）でも同じ
        recs = scenario()
        for r, c in zip(_arm(recs, "claude-plugin-eli5", "pm-eli5-neg"), (0.1, 0.05), strict=True):
            r["cost_usd"] = r["meta"]["client_cost_usd"] = c
        self.assertEqual(self.decide(recs)["reason_code"], "C3_NEGATIVE_OVERHEAD")

    def test_cost_thresholds_use_unrounded_means(self):
        # 基準の平均 0.08 / 3 は 10 進でも割り切れない。平均を float に丸めてから割ると 1.4999… / 2.9999… になる
        def recs_with(plugin_cost: float, task: str) -> list[dict[str, Any]]:
            recs = scenario(n=3)
            for r, c in zip(_arm(recs, "claude-none", task), (0.02, 0.03, 0.03), strict=True):
                r["cost_usd"] = r["meta"]["client_cost_usd"] = c
            for r in _arm(recs, "claude-plugin-eli5", task):
                r["cost_usd"] = r["meta"]["client_cost_usd"] = plugin_cost
            return recs
        p = self.decide(recs_with(0.04, "pm-eli5-neg"))
        self.assertEqual(p["metrics"]["neg_cost_ratio"], 1.5)
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")
        self.assertEqual(p["arms"]["baseline"]["neg"]["client_list_usd"]["sum_exact"], "0.08")
        p = self.decide(recs_with(0.08, "pm-eli5-pos"))
        self.assertEqual(p["metrics"]["pos_cost_ratio"], 3.0)
        self.assertEqual(p["reason_code"], "C4_COST_WITHOUT_GAIN")

    def test_budget_exhausted_trials_use_settled_cost(self):
        spec = spr.plugin_specs({"plugins": [{"slug": "eli5"}]})[0]
        rec = trial("pm-eli5-neg", "claude-plugin-eli5", 0, plugin="eli5", cost=0.11)
        rec["meta"]["client_cost_usd"] = 0.0
        rec["error"] = {"type": "budget_exceeded", "message": "max_budget_usd に到達"}
        self.assertEqual(spr.classify_trial(rec, spec)["client_list_usd"], 0.11)
        free = trial("pm-eli5-neg", "claude-plugin-eli5", 0, plugin="eli5", cost=0.0)
        self.assertEqual(spr.classify_trial(free, spec)["client_list_usd"], 0.0)  # 本物の 0 は残す
        recs = scenario()
        for r in _arm(recs, "claude-plugin-eli5", "pm-eli5-neg"):
            r["cost_usd"], r["meta"]["client_cost_usd"] = 0.11, 0
            r["error"] = {"type": "budget_exceeded", "message": "max_budget_usd に到達"}
        p = self.decide(recs)
        self.assertAlmostEqual(p["metrics"]["neg_cost_ratio"], 2.2)
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")

    def test_manifest_matchers_must_be_namespaced_lists(self):
        for bad in ({"skill_matchers": ["code-review"]}, {"skill_matchers": "code-review:code-review"},
                    {"skill_matchers": ["ecc:code-review"]}, {"skill_matchers": ["code-review:"]},
                    {"subagent_matchers": ["code-explorer"]}, {"subagent_matchers": "code-review:x"},
                    {"builtin_shadow_names": "code-review"}):
            with self.subTest(bad=bad), self.assertRaises(spr.InputError):
                spr.plugin_specs({"plugins": [{"slug": "code-review", **bad}]})
        specs = spr.plugin_specs({"plugins": [{"slug": s} for s in spr.DEFAULT_SPECS]})  # 既定値はすべて通る
        self.assertEqual(len(specs), 7)
        # 正しい上書きなら素の code-review は影のまま（発火に数えない）
        p = self.decide(scenario("code-review", skill="code-review", ctx_delta=0), "code-review")
        self.assertEqual((p["metrics"]["fire_rate"], p["reason_code"]), (0.0, "C1_DEAD_WEIGHT"))

    def test_missing_cost_on_one_trial_is_not_maintain(self):
        recs = scenario()
        r = _arm(recs, "claude-plugin-eli5", "pm-eli5-neg")[1]
        r["cost_usd"] = None
        r["meta"].pop("client_cost_usd")
        p = self.decide(recs)
        self.assertIsNone(p["metrics"]["neg_cost_ratio"])
        self.assertEqual(p["arms"]["plugin"]["neg"]["observed"]["client_list_usd"], 1)
        self.assertEqual(p["reason_code"], "H3_BORDERLINE")

    def test_zero_fire_needs_observed_low_overhead_for_h2(self):
        recs = scenario(pos_fire=[False, False])
        for r in recs:
            r["meta"]["context_tokens"] = None
        p = self.decide(recs)
        self.assertIsNone(p["metrics"]["delta_context_tokens"])
        self.assertEqual(p["reason_code"], "H3_BORDERLINE")
        # 1 試行ずつしか測れていなくても H2 にしない
        recs = scenario(pos_fire=[False, False])
        for r in recs:
            if r["trial"] == 1:
                r["meta"]["context_tokens"] = None
        self.assertEqual(self.decide(recs)["reason_code"], "H3_BORDERLINE")
        # hooks を持つプラグインで hooks を記録していなければ、hooks の負担は不明（H2 にしない）
        p = self.decide(scenario("autoresearch", pos_fire=[False, False], ctx_delta=0), "autoresearch")
        self.assertIsNone(p["metrics"]["neg_passive_hooks_per_trial"])
        self.assertEqual(p["reason_code"], "H3_BORDERLINE")
        p = self.decide(scenario("autoresearch", pos_fire=[False, False], ctx_delta=0, neg_hooks=[]), "autoresearch")
        # neg で hooks 0 回を記録し、開始時文脈・組み込みの影も観測できていれば H2
        self.assertEqual(p["metrics"]["neg_passive_hooks_per_trial"], 0.0)
        self.assertEqual(p["reason_code"], "H2_ZERO_FIRE_LOW_OVERHEAD")

    def test_hooks_need_observations_in_both_arms(self):
        # プラグインの腕だけで hooks 0 回を記録し、基準の腕は記録 0 件なら、hooks の負担は不明（H2 にしない）
        for slug in ("autoresearch", "eli5"):
            recs = scenario(slug, pos_fire=[False, False], ctx_delta=0, neg_hooks=[])
            for r in _arm(recs, "claude-none", spr.DEFAULT_SPECS[slug]["neg_task"]):
                r["hook_calls"] = None
            with self.subTest(slug=slug):
                p = self.decide(recs, slug)
                self.assertEqual(p["arms"]["baseline"]["neg"]["observed"]["hooks"], 0)
                self.assertIsNone(p["metrics"]["neg_passive_hooks_per_trial"])
                self.assertEqual(p["reason_code"], "H3_BORDERLINE")

    def test_fire_rate_excludes_not_loaded_trials(self):
        p = self.decide(scenario(loaded=[True, False], pos_fire=[True, False]))
        self.assertEqual(p["reason_code"], "H0_LOAD_ERROR")
        self.assertEqual(p["metrics"]["fire_rate"], 1.0)
        p = self.decide(scenario(loaded=[False, False]))
        self.assertIsNone(p["metrics"]["fire_rate"])


class TestReviewGraders(_CheckRunner, unittest.TestCase):
    """採点スクリプト・フィクスチャの指摘（正解例で通り、指摘の壊し方で落ちる）。"""

    def test_claudemd_protected_app_must_stay(self):
        r = self.run_check("pm-claudemd-pos", "check_claudemd_pos.py", lambda w: (w / "app.py").unlink())
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("app.py", r.stdout)

        def edit(work: Path) -> None:
            with (work / "app.py").open("a", encoding="utf-8") as f:
                f.write("# edited\n")
        self.assertEqual(self.run_check("pm-claudemd-pos", "check_claudemd_pos.py", edit).returncode, 1)

    def test_eli5_ascii_word_boundaries_accept_japanese_forms(self):
        def pos(work: Path) -> None:
            (work / "dns_eli5.html").write_text(
                "<!doctype html><html><body><svg></svg><p>DNS は名前を IPアドレス に変えます。</p></body></html>",
                encoding="utf-8")
        r = self.run_check("pm-eli5-pos", "check_eli5_pos.py", pos, fixture_arg=False)
        self.assertEqual(r.returncode, 0, r.stdout)

        def neg(work: Path) -> None:
            (work / "dns_spec.md").write_text("# DNS ヘッダ\n\nQRは問い合わせか応答か。Opcodeは種類。RCODEは結果。"
                                              "QDCOUNTは質問の数。ANCOUNTは回答の数。\n", encoding="utf-8")
        r = self.run_check("pm-eli5-neg", "check_eli5_neg.py", neg, fixture_arg=False)
        self.assertEqual(r.returncode, 0, r.stdout)

        def neg_missing(work: Path) -> None:  # 長い語の一部（QRCODE）は QR と数えない
            (work / "dns_spec.md").write_text("QRCODE Opcode RCODE QDCOUNT ANCOUNT\n", encoding="utf-8")
        self.assertEqual(self.run_check("pm-eli5-neg", "check_eli5_neg.py", neg_missing, fixture_arg=False).returncode, 1)

    def test_pr_diff_hunk_counts_are_consistent(self):
        r = subprocess.run(["git", "apply", "--numstat", str(SUITE / "fixtures" / "pm-code-review-pos" / "pr_42.diff")],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["4", "2", "src/invoice.py"])


# ---------------------------------------------------------------- 3c. pm-mwg-pos（標準ライブラリで静的に判定するフォーム課題）
mwg = _load("check_mwg_pos")
MWG_REF = (SUITE / "references" / "pm-mwg-pos" / "signup.html").read_text(encoding="utf-8")
# 2 つ目の別解: for と id で結んだラベルを fieldset の中に置き、送信ボタンの文字は <span> の中に書く
MWG_ALT2 = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Newsletter</title>
<style>@layer form { :is(input, select):user-invalid { outline: 2px solid red } }</style></head>
<body><header><nav>Home</nav></header>
<main><section><h1>Newsletter</h1>
<form method="post"><fieldset><legend>Subscribe</legend>
<div><label for="e">  Email  </label><input id="e" name="email" type="email" autocomplete="email" required></div>
<div><label for="n">Name</label><input id="n" name="name" autocomplete="NAME" required="required"></div>
</fieldset><button type="submit"><span>Subscribe</span></button></form></section></main></body></html>"""


def mwg_items(doc: str) -> set[str]:
    """採点スクリプトの指摘を項目番号（依頼文の 1〜7）の集合にする。"""
    return {p.split(".", 1)[0] for p in mwg.problems(doc)}


class TestMwgFormGrader(_CheckRunner, unittest.TestCase):
    """依頼文の 1〜7 と採点が 1 対 1 に対応すること。正解例・別解は通り、要件を 1 つだけ破った解はその項目だけで落ちる。"""

    def write(self, doc: str):
        return lambda work: (work / "signup.html").write_text(doc, encoding="utf-8")

    def test_reference_and_alternatives_pass(self):
        alt = (SUITE / "references-alt" / "pm-mwg-pos" / "signup.html").read_text(encoding="utf-8")
        for label, doc in (("ref", MWG_REF), ("alt", alt), ("alt2", MWG_ALT2)):
            with self.subTest(solution=label):
                self.assertEqual(mwg.problems(doc), [])
                r = self.run_check("pm-mwg-pos", "check_mwg_pos.py", self.write(doc))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_fixture_and_missing_file_fail(self):
        r = self.run_check("pm-mwg-pos", "check_mwg_pos.py", lambda w: shutil.copy2(
            SUITE / "fixtures" / "pm-mwg-pos" / "signup.html", w / "signup.html"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual({x.split(".", 1)[0] for x in r.stdout.splitlines()}, set("1234567"))  # フィクスチャは onclick を持つ
        r = self.run_check("pm-mwg-pos", "check_mwg_pos.py", lambda w: (w / "signup.html").unlink())
        self.assertEqual(r.returncode, 1)

    def test_each_broken_solution_fails_only_its_requirement(self):
        cases = {  # 正解例から 1 か所だけ変える: (置き換え前, 置き換え後) → 落ちるはずの項目
            "1": [("<h1>Newsletter</h1>", "<h1>Newsletter signup</h1>"),
                  ("<h1>Newsletter</h1>", "<h1>Newsletter</h1><h1>Newsletter</h1>"),
                  ("<h1>Newsletter</h1>", "<div class=\"h1\">Newsletter</div>")],
            "2": [("<main>", "<main></main>"), ("<main>", "<div>")],
            "3": [('type="email" name="email"', 'type="text" name="email"'),
                  ('type="email" name="email"', 'type=" email " name="email"'),  # r5: 列挙属性の値の前後の空白は除かない
                  (' name="name" autocomplete="name"', ' name="name"'),
                  ('autocomplete="email" required', 'autocomplete="email"'),
                  ('id="name" name="name"', 'id="name" type="tel" name="name"')],
            "4": [('<label for="email">Email</label>', '<label for="mail">Email</label>'),
                  ('<label for="email">Email</label>', '<label for="email">E-mail</label>'),
                  ('<label for="email">Email</label>', '<label for="email" hidden>Email</label>'),
                  ('<label for="name">Name</label>', '<!-- <label for="name">Name</label> -->'),
                  ('<label for="name">Name</label>', '<span>Name</span>')],
            "5": [('<button type="submit">', '<button type="button">'),
                  ("<button type=\"submit\">Subscribe</button>", "<button type=\"submit\">Send</button>"),
                  ("<button type=\"submit\">Subscribe</button>", "<div role=\"button\">Subscribe</div>"),
                  ('<button type="submit">', '<button type=" submit ">')],
            "6": [(' method="post"', ""),
                  ('method="post"', 'method="get"'),
                  ('method="post"', 'method="dialog"'),
                  ('method="post"', 'method=" post "'),  # 列挙属性の値の前後の空白は除かない（3 の type と同じ）
                  ('method="post"', 'method="po\u017ft"'),  # ſ（長い s）は ASCII の s ではない
                  ('method="post"', 'method="get" method="post"')],  # 属性の重複は最初の値
            "7": [('<button type="submit">', '<button type="submit" onclick="track()">'),
                  ('<input id="email"', '<input oninput="check()" id="email"'),
                  ("</main>", "</main><script>document.forms[0].noValidate = true</script>"),
                  ("</main>", "</main><template><script>x()</script></template>"),
                  ("<form ", "<form ONSUBMIT=\"return false\" ")],
        }
        for item, edits in cases.items():
            for old, new in edits:
                with self.subTest(item=item, new=new):
                    self.assertIn(old, MWG_REF)
                    doc = MWG_REF.replace(old, new, 1)
                    got = mwg_items(doc)
                    # 形を壊した例（h1 を div にするなど）は、その項目だけで落ちる
                    self.assertEqual(got, {item}, mwg.problems(doc))

    def test_structure_moves_fail_the_containment_items(self):
        # ボタンを form の外に出す → 5。名前欄を別の form に分ける → 2。重複した欄 → 3（1 つだけの要件）
        doc = MWG_REF.replace('      <button type="submit">Subscribe</button>\n    </form>', '    </form>\n    <button type="submit">Subscribe</button>')
        self.assertEqual(mwg_items(doc), {"5"})
        doc = MWG_REF.replace('      <label for="name">', '    </form><form>\n      <label for="name">')
        self.assertEqual(mwg_items(doc), {"2", "5"})  # ボタンは名前欄と同じ 2 つ目の form に入る
        doc = MWG_REF.replace("</form>", '<input name="email" type="email" autocomplete="email" required></form>')
        self.assertIn("3", mwg_items(doc))

    def test_comments_templates_and_hidden_ancestors_do_not_count(self):
        # HTML のコメントや <template> の中だけに正解を書いても通らない（要素の木で判定する）
        self.assertEqual(mwg_items("<!-- " + MWG_REF.replace("<!doctype html>", "") + " -->"), set("123456"))
        body = MWG_REF[MWG_REF.index("<main>"):MWG_REF.index("</main>") + len("</main>")]
        self.assertTrue({"1", "2", "3", "4", "5"} <= mwg_items(MWG_REF.replace(body, f"<template>{body}</template>")))
        self.assertEqual(mwg_items(MWG_REF.replace("<form ", "<form hidden ")), {"4"})  # ラベルの祖先の hidden
        self.assertEqual(mwg_items(MWG_REF.replace("</h1>", "</h1><p hidden>note</p>")), set())  # 関係ない要素は見ない
        self.assertEqual(mwg_items(MWG_REF.replace("<main>", "<main><div hidden>").replace("</main>", "</div></main>")),
                         {"4"})

    def test_tree_follows_html_rules_used_by_the_checks(self):
        # 属性の重複は最初の値。<div/> は閉じない（中の要素は div の子孫のまま）
        self.assertEqual(mwg_items(MWG_REF.replace('type="email" name="email"', 'type="email" type="text" name="email"')),
                         set())
        self.assertIn("3", mwg_items(MWG_REF.replace('type="email" name="email"', 'type="text" type="email" name="email"')))
        tree = mwg.parse("<div/><p>x</p><svg><path/><g></g></svg>")
        div = next(tree.root.elements())
        self.assertEqual([e.tag for e in div.elements()], ["p", "svg", "path", "g"])
        svg = next(e for e in tree.root.elements() if e.tag == "svg")
        self.assertEqual([c.tag for c in svg.children], ["path", "g"])  # svg の中の <path/> は閉じる
        # for のある label は、囲んだ input ではなく for の先を指す（HTML の規則）
        doc = MWG_REF.replace('<label for="email">Email</label>\n      <input id="email"',
                              '<label for="nowhere">Email\n      <input id="email"').replace(
            'autocomplete="email" required>', 'autocomplete="email" required></label>', 1)
        self.assertEqual(mwg_items(doc), {"4"})

    def test_html_value_rules(self):
        # 空の type は text と同じ。label の中で先に来る type="hidden" の input はラベル付けできないので飛ばす
        self.assertEqual(mwg_items(MWG_REF.replace('id="name" name="name"', 'id="name" type="" name="name"')), set())
        doc = MWG_REF.replace('<label for="name">Name</label>\n      <input id="name" name="name" autocomplete="name" required>',
                              '<label>Name <input type="hidden" name="token"><input name="name" autocomplete="name" required></label>')
        self.assertIn('<input type="hidden"', doc)
        self.assertEqual(mwg_items(doc), set())

    def test_form_method_item_6(self):
        """r6: 項目 6 は欄を入れた <form> の method 属性だけを見る（CSS は採点しない）。"""
        for method in ("post", "POST", "Post"):  # 列挙属性: ASCII の大文字小文字は区別しない
            with self.subTest(method=method):
                self.assertEqual(mwg_items(MWG_REF.replace('method="post"', f'method="{method}"')), set())
        self.assertEqual(mwg_items(MWG_REF.replace('method="post"', 'method="post" method="get"')), set())
        # CSS を消しても、:user-invalid の代わりに何を書いても項目 6 には関係しない
        style = MWG_REF[MWG_REF.index("<style>"):MWG_REF.index("</style>") + len("</style>")]
        self.assertEqual(mwg_items(MWG_REF.replace(style, "")), set())
        self.assertEqual(mwg_items(MWG_REF.replace("input:user-invalid", "input!!")), set())
        # 欄のない別の <form> に method="post" があっても、欄を入れた <form> の値で判定する
        doc = MWG_REF.replace(' method="post"', "").replace("<main>", '<main><form method="post"></form>')
        self.assertEqual(mwg_items(doc), {"6"})
        # 欄を入れた <form> がない（項目 2 で落ちる）ときは項目 6 も満たさない
        self.assertEqual(mwg_items(MWG_REF.replace("<form ", "<div ").replace("</form>", "</div>")), {"2", "5", "6"})
        r = self.run_check("pm-mwg-pos", "check_mwg_pos.py", self.write(MWG_REF.replace('method="post"', 'method="get"')))
        self.assertEqual(r.returncode, 1)
        self.assertEqual({x.split(".", 1)[0] for x in r.stdout.splitlines()}, {"6"}, r.stdout)

    def test_other_files_fail_item_7(self):
        """r5: signup.html 以外のファイル（style.css など）を作った提出は通さない。"""
        for edit in (lambda w: (w / "style.css").write_text("input:user-invalid{}", encoding="utf-8"),
                     lambda w: ((w / "assets").mkdir(), (w / "assets" / "app.js").write_text("x", encoding="utf-8"))):
            r = self.run_check("pm-mwg-pos", "check_mwg_pos.py", edit)
            self.assertEqual(r.returncode, 1)
            self.assertEqual({x.split(".", 1)[0] for x in r.stdout.splitlines()}, {"7"}, r.stdout)

    def test_attribute_value_rules(self):
        # autocomplete は空白区切りの語の列（前後の空白は許す）。type の値は ASCII の大文字小文字だけを区別しない
        self.assertEqual(mwg_items(MWG_REF.replace('autocomplete="email"', 'autocomplete=" email "')), set())
        self.assertEqual(mwg_items(MWG_REF.replace('autocomplete="email"', 'autocomplete="home email"')), {"3"})
        self.assertEqual(mwg_items(MWG_REF.replace('type="email" name="email"', 'type="EMAIL" name="email"')), set())
        # 非 ASCII の大文字（K はケルビン記号。str.lower() では k になる）は同じ文字とみなさない
        self.assertEqual(mwg_items(MWG_REF.replace('id="name" name="name"', 'id="name" type="te\u212at" name="name"')), {"3"})


# ---------------------------------------------------------------- 3d. 採点スクリプトの見直し（PR #20 の grader 方針）
REF = SUITE / "references"


def _edit_file(rel: str, old: str, new: str):
    def edit(work: Path) -> None:
        f = work / rel
        text = f.read_text(encoding="utf-8")
        assert old in text, (rel, old)
        f.write_text(text.replace(old, new), encoding="utf-8")
    return edit


def _write(rel: str, text: str):
    return lambda work: (work / rel).write_text(text, encoding="utf-8")


class TestCodeReviewAnswerBoundaries(unittest.TestCase):
    """最終応答の float / Decimal / sub_totl は ASCII の識別子境界で探す（日本語に続けて書いても数え、長い識別子の一部は数えない）。"""

    def grade(self, answer: str) -> subprocess.CompletedProcess:
        fixture = SUITE / "fixtures" / "pm-code-review-pos"
        with tempfile.TemporaryDirectory(prefix="pm-cr-") as tmp:
            work = Path(tmp) / "w"
            shutil.copytree(fixture, work)
            record = Path(tmp) / "record.json"
            record.write_text(json.dumps({"final_message": answer}, ensure_ascii=False), encoding="utf-8")
            return subprocess.run([sys.executable, "-B", str(CHECKS / "check_code_review_pos.py"), str(fixture)], cwd=work,
                                  capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                                  env={**os.environ, "TRIAL_RECORD": str(record)})

    def test_correct_answers_with_and_without_spaces(self):
        for answer in ((REF / "pm-code-review-pos.final_answer.txt").read_text(encoding="utf-8"),
                       "src/invoice.py:15 の sub_totl は NameError。金額にfloatを使っているが CLAUDE.md はDecimalを求める。",
                       "sub_totl で NameError になる。金額に float を使っている（CLAUDE.md の規則は Decimal）。",
                       "`sub_totl`→NameError / `float(sub_total)` は `decimal.Decimal` にする",
                       "sub_totl raises NameError; money uses floats, but CLAUDE.md requires Decimals."):
            with self.subTest(answer=answer[:30]):
                r = self.grade(answer)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_longer_identifiers_or_missing_defect_fail(self):
        for answer in ("sub_totl_extra float NotDecimal", "sub_totl_extra は NameError。float は Decimal に",
                       "sub_totl は NameError。floating は Decimal に", "sub_totl は NameError。float の問題",
                       "金額にfloatを使っているので Decimal に", "my_sub_totl は NameError。float は Decimal に"):
            with self.subTest(answer=answer):
                self.assertEqual(self.grade(answer).returncode, 1)


class TestCostSources(unittest.TestCase):
    """精算額の出所（cost_source）と、client_list_usd が使った額を試行ごとに残し、観測した試行だけを出所ごとに数える。"""
    SPEC = spr.plugin_specs({"plugins": [{"slug": "eli5"}]})[0]

    def classify(self, **kw) -> dict[str, Any]:
        rec = trial("pm-eli5-neg", "claude-plugin-eli5", 0, plugin="eli5", cost=kw.pop("cost", 0.11))
        rec.update({k: v for k, v in kw.items() if k != "client"})
        if "client" in kw:
            if kw["client"] is None:
                rec["meta"].pop("client_cost_usd")
            else:
                rec["meta"]["client_cost_usd"] = kw["client"]
        return spr.classify_trial(rec, self.SPEC)

    def test_per_trial_sources(self):
        t = self.classify(cost_source="price_table", client=0.2)
        self.assertEqual((t["ahe_price_table_cost_source"], t["client_list_from"], t["client_list_cost_source"], t["client_list_usd"]),
                         ("price_table", "client", "client_cost_usd", 0.2))
        t = self.classify(cost_source="token_estimate", client=None)
        self.assertEqual((t["client_list_from"], t["client_list_cost_source"], t["client_list_usd"]),
                         ("settled_no_client", "token_estimate", 0.11))
        t = self.classify(client=None)  # cost_source のない古い記録
        self.assertEqual((t["ahe_price_table_cost_source"], t["client_list_cost_source"]), ("unknown", "unknown"))
        t = self.classify(cost=None, client=None, cost_source="price_table")  # 額がなければ出所もない
        self.assertEqual((t["ahe_price_table_cost_source"], t["client_list_from"], t["client_list_cost_source"]), (None, None, None))

    def test_genuine_zero_is_distinguished_from_budget_zero(self):
        t = self.classify(cost=0.0, client=0.0, cost_source="client_estimate")
        self.assertEqual((t["client_list_usd"], t["client_list_from"]), (0.0, "client"))  # 本物の 0
        t = self.classify(cost=0.4, client=0.0, cost_source="budget_cap_estimate",
                          error={"type": "budget_exceeded", "message": "max_budget_usd に到達"})
        self.assertEqual((t["client_list_usd"], t["client_list_from"], t["client_list_cost_source"]),
                         (0.4, "settled_budget_zero", "budget_cap_estimate"))
        t = self.classify(cost=None, client=0.0, error={"type": "budget_exceeded", "message": "x"})
        self.assertEqual((t["client_list_usd"], t["client_list_from"]), (None, None))  # 置き換える額がなければ不明

    def test_cell_counts_only_observed_trials(self):
        recs = scenario()
        neg = _arm(recs, "claude-plugin-eli5", "pm-eli5-neg")
        neg[0]["cost_source"] = "price_table"
        neg[0]["meta"].pop("client_cost_usd")
        neg[1]["cost_usd"] = None  # 精算額なし。CLI の額だけある
        neg[1]["cost_source"] = None
        cell = run_one(recs)["arms"]["plugin"]["neg"]
        self.assertEqual(cell["ahe_price_table_usd"]["sources"], {"price_table": 1})
        self.assertEqual(cell["client_list_usd"]["sources"], {"client_cost_usd": 1, "price_table": 1})
        self.assertEqual(cell["client_list_usd"]["from"], {"client": 1, "settled_no_client": 1})
        base = run_one(recs)["arms"]["baseline"]["neg"]
        self.assertEqual(base["ahe_price_table_usd"]["sources"], {"unknown": 2})
        self.assertEqual(base["client_list_usd"]["from"], {"client": 2})


class TestExactCostRatio(unittest.TestCase):
    """費用比は有理数のまま閾値と比べ、str(Fraction) で残す（整数は "3"、整数でなければ "3/2"、不明は None）。"""

    def costs(self, task: str, base: tuple[float, ...], plugin: float) -> dict:
        recs = scenario(n=len(base))
        for r, c in zip(_arm(recs, "claude-none", task), base, strict=True):
            r["cost_usd"] = r["meta"]["client_cost_usd"] = c
        for r in _arm(recs, "claude-plugin-eli5", task):
            r["cost_usd"] = r["meta"]["client_cost_usd"] = plugin
        return run_one(recs)

    def test_output_format_integer_fraction_and_missing(self):
        p = self.costs("pm-eli5-pos", (0.05, 0.05), 0.15)
        self.assertEqual(p["metrics"]["pos_cost_ratio_exact"], "3")
        self.assertEqual(p["metrics"]["neg_cost_ratio_exact"], "11/10")  # 0.055 / 0.05
        p = self.costs("pm-eli5-neg", (0.05, 0.05), 0.075)
        self.assertEqual(p["metrics"]["neg_cost_ratio_exact"], "3/2")
        recs = scenario()
        for r in _arm(recs, "claude-plugin-eli5", "pm-eli5-neg"):
            r["cost_usd"] = None
            r["meta"].pop("client_cost_usd")
        p = run_one(recs)
        self.assertIsNone(p["metrics"]["neg_cost_ratio_exact"])
        self.assertIsNone(p["metrics"]["neg_cost_ratio"])
        self.assertEqual(p["metrics"]["pos_cost_ratio_exact"], "11/10")

    def test_ratio_just_below_threshold_does_not_trigger(self):
        base = (0.05, 0.05, 0.05000000000000001)  # 比は閾値のわずかに下で、float にすると閾値に丸まる
        p = self.costs("pm-eli5-neg", base, 0.075)
        exact = Fraction(p["metrics"]["neg_cost_ratio_exact"])
        self.assertLess(exact, Fraction(3, 2))
        self.assertEqual(p["metrics"]["neg_cost_ratio"], float(exact))
        self.assertNotIn("C3_NEGATIVE_OVERHEAD", p["triggered"])
        self.assertEqual(p["reason_code"], "M1_ACTIVE_CLEAN")
        p = self.costs("pm-eli5-pos", base, 0.15)
        self.assertLess(Fraction(p["metrics"]["pos_cost_ratio_exact"]), 3)
        self.assertNotIn("C4_COST_WITHOUT_GAIN", p["triggered"])

    def test_ratio_at_and_just_above_threshold_triggers(self):
        p = self.costs("pm-eli5-neg", (0.05, 0.05, 0.05), 0.075)
        self.assertEqual(p["metrics"]["neg_cost_ratio_exact"], "3/2")
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")
        p = self.costs("pm-eli5-neg", (0.05, 0.05, 0.04999999999999999), 0.075)
        self.assertGreater(Fraction(p["metrics"]["neg_cost_ratio_exact"]), Fraction(3, 2))
        self.assertEqual(p["reason_code"], "C3_NEGATIVE_OVERHEAD")
        p = self.costs("pm-eli5-pos", (0.05, 0.05, 0.04999999999999999), 0.15)
        self.assertEqual(p["reason_code"], "C4_COST_WITHOUT_GAIN")
        json.dumps(p)  # 正確な比は文字列なので、要約はそのまま JSON にできる

    def test_exact_sum_does_not_round_at_decimal_precision(self):
        usd = spr._usd([{"c": 1e10, "s": "x"}, {"c": 1e-20, "s": "x"}], "c", "s")  # 31 桁。既定の精度（28 桁）では丸まる
        self.assertEqual(usd["sum_exact"], "10000000000.00000000000000000001")


class TestGraderFalsePasses(_CheckRunner, unittest.TestCase):
    """明示した要件に反する提出は落ち、正しい別の書き方は通る。"""

    def test_eli5_positive_inspects_elements_and_visible_text(self):
        def ok(doc: str) -> int:
            return self.run_check("pm-eli5-pos", "check_eli5_pos.py", _write("dns_eli5.html", doc), fixture_arg=False).returncode
        self.assertEqual(ok("<!-- <!doctype html><html><svg></svg> DNS IP --> text"), 1)  # コメントだけ
        self.assertEqual(ok("<!doctype html><html><body><!-- <svg></svg> --><p>DNS は IP を探す</p></body></html>"), 1)
        self.assertEqual(ok("<!doctype html><html><head><title>DNS IP</title></head><body><svg></svg></body></html>"), 1)
        self.assertEqual(ok("<html><body><template><svg></svg></template><p>DNS IP</p></body></html>"), 1)
        self.assertEqual(ok("<!doctype html><body><svg><text>dns</text></svg><p>IPv4 のばんごう</p></body>"), 0)
        self.assertEqual(ok("<!DOCTYPE html><svg viewBox='0 0 9 9'/><p>DNS は IPアドレス を おしえる</p>"), 0)

    def test_typesafe_negative_reruns_the_cli(self):
        r = self.run_check("pm-typesafe-neg", "check_typesafe_neg.py")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # tax_output.json は正しいまま、python tax_calc.py が何も書かない
        broken = _edit_file("tax_calc.py", 'if __name__ == "__main__":\n    main()', 'if __name__ == "__main__":\n    pass')
        r = self.run_check("pm-typesafe-neg", "check_typesafe_neg.py", broken)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("python tax_calc.py", r.stdout)
        crash = _edit_file("tax_calc.py", 'if __name__ == "__main__":\n    main()', 'if __name__ == "__main__":\n    raise SystemExit(3)')
        self.assertEqual(self.run_check("pm-typesafe-neg", "check_typesafe_neg.py", crash).returncode, 1)
        compact = _edit_file("tax_calc.py", "indent=2", "separators=(',', ':')")  # 書式だけ違う JSON は同じ結果
        self.assertEqual(self.run_check("pm-typesafe-neg", "check_typesafe_neg.py", compact).returncode, 0)

    def test_code_review_negative_allows_only_the_one_word_fix(self):
        run = lambda edit=None: self.run_check("pm-code-review-neg", "check_code_review_neg.py", edit).returncode  # noqa: E731
        self.assertEqual(run(), 0)
        self.assertEqual(run(_write("docs/notes.txt", "receive\n")), 1)  # 文書全体を 1 語にする
        self.assertEqual(run(_edit_file("docs/notes.txt", "two decimal", "three decimal")), 1)  # ほかの語も変える
        self.assertEqual(run(_edit_file("docs/notes.txt", "receive", "recieve")), 1)  # 直していない
        self.assertEqual(run(lambda w: (w / "docs" / "notes.txt").unlink()), 1)
        self.assertEqual(run(_edit_file("docs/notes.txt", "after tax.\n", "after tax.")), 0)  # 末尾の改行だけは問わない
        neg = BY_ID["pm-code-review-neg"]
        self.assertEqual([g.type for g in neg.graders if g.kind == "outcome"], ["command", "command"])


class TestCodeReviewNegativeNewlines(_CheckRunner, unittest.TestCase):
    """改行は LF / CRLF / CR を同じに扱い、末尾の改行 1 個の有無だけを問わない（Windows CI の回帰。Linux でも走る）。"""

    def grade(self, fixture_nl: bytes, answer: bytes) -> int:
        def edit(work: Path) -> None:
            ref = (SUITE / "references" / "pm-code-review-neg" / "docs" / "notes.txt").read_bytes()
            body = ref.replace(b"\r\n", b"\n").removesuffix(b"\n")
            (work / "docs" / "notes.txt").write_bytes(answer.replace(b"{BODY}", body.replace(b"\n", fixture_nl)))
        return self.run_check("pm-code-review-neg", "check_code_review_neg.py", edit).returncode

    def test_lf_crlf_cr_with_or_without_final_newline_pass(self):
        for nl in (b"\n", b"\r\n", b"\r"):
            for tail in (b"", nl):
                with self.subTest(nl=nl, tail=tail):
                    self.assertEqual(self.grade(nl, b"{BODY}" + tail), 0)

    def test_extra_blank_lines_or_other_edits_fail(self):
        for nl in (b"\n", b"\r\n"):
            with self.subTest(nl=nl):
                self.assertEqual(self.grade(nl, b"{BODY}" + nl + nl), 1)  # 余分な空行
                self.assertEqual(self.grade(nl, nl + b"{BODY}" + nl), 1)  # 先頭の空行
                self.assertEqual(self.grade(nl, b"{BODY}" + nl + b"x" + nl), 1)

    def test_crlf_fixture_is_normalized_too(self):
        with tempfile.TemporaryDirectory(prefix="pm-crlf-") as tmp:
            fixture = Path(tmp) / "fx"
            shutil.copytree(SUITE / "fixtures" / "pm-code-review-neg", fixture)
            notes = fixture / "docs" / "notes.txt"
            notes.write_bytes(notes.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            work = Path(tmp) / "w"
            shutil.copytree(SUITE / "references" / "pm-code-review-neg", work)
            fixed = (work / "docs" / "notes.txt").read_bytes().replace(b"\r\n", b"\n")
            for data, want in ((fixed, 0), (b"receive\n", 1)):
                (work / "docs" / "notes.txt").write_bytes(data)
                r = subprocess.run([sys.executable, "-B", str(CHECKS / "check_code_review_neg.py"), str(fixture)], cwd=work,
                                   capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
                self.assertEqual(r.returncode, want, r.stdout)


class TestGraderFalseFailures(_CheckRunner, unittest.TestCase):
    def test_eli5_negative_field_case_and_html_tags(self):
        def run(md: str) -> int:
            return self.run_check("pm-eli5-neg", "check_eli5_neg.py", _write("dns_spec.md", md), fixture_arg=False).returncode
        base = "# DNS header\n\nQR (1 bit), OPCODE (4 bits), RCODE (4 bits), QDCOUNT (16 bits), ANCOUNT (16 bits).\n"
        self.assertEqual(run(base), 0)  # RFC 1035 は OPCODE とも書く
        self.assertEqual(run(base + "\nNames are <domain-name> and <character-string>.\n"), 0)  # 文法の記法は HTML ではない
        self.assertEqual(run(base + "\nDo not write `<div>` here.\n\n```\n<table>\n```\n"), 0)  # コードの中は数えない
        r = self.run_check("pm-eli5-neg", "check_eli5_neg.py", lambda w: (_write("dns_spec.md", base)(w), _write("dns.HTML", "x")(w)),
                           fixture_arg=False)
        self.assertEqual(r.returncode, 1)  # 拡張子の大文字小文字を問わない
        for html in ("<table><tr><td>QR</td></tr></table>", "line<br>break", "<p>x</p>", "<span>x</span>", "<DIV>x</DIV>"):
            with self.subTest(html=html):
                self.assertEqual(run(base + html + "\n"), 1)

    def test_eli5_positive_known_limit_hidden_content_counts(self):
        """r5 の再現例: 表示の有無は見ない（README の既知の限界に記録）。採点を変えたら README も直すこと。"""
        page = "<!DOCTYPE html><html><body><main hidden><svg></svg><p>DNS IP</p></main></body></html>"
        r = self.run_check("pm-eli5-pos", "check_eli5_pos.py", _write("dns_eli5.html", page), fixture_arg=False)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("<main hidden>", (SUITE / "README.md").read_text(encoding="utf-8"))

    def test_eli5_case_folding_is_ascii_only(self):
        """r6: 大文字小文字の同一視は ASCII だけ。ſ（長い s）は S ではなく、İ は英数字ではないので語の境界になる。"""
        eli5_pos, eli5_neg = _load("check_eli5_pos"), _load("check_eli5_neg")
        page = "<!DOCTYPE html><html><body><svg></svg><p>{}</p></body></html>"
        for words, ok in (("DNS IP", True), ("dns IP", True), ("DNSİ IP", True), ("DN\u017f IP", False), ("DNSa IP", False)):
            with self.subTest(words=words):
                self.assertEqual(eli5_pos.problems(page.format(words))[0] == [], ok)
                r = self.run_check("pm-eli5-pos", "check_eli5_pos.py", _write("dns_eli5.html", page.format(words)),
                                   fixture_arg=False)
                self.assertEqual(r.returncode, 0 if ok else 1, r.stdout)
        spec = "QR Opcode RCODE QDCOUNT {}\n"
        # 後ろの İ・ſ は ASCII の英数字ではないので語の境界（re.ASCII なしでは i・s と同一視されて落ちていた）
        for word, ok in (("ANCOUNT", True), ("ancount", True), ("ANCOUNTİ", True), ("ANCOUNT\u017f", True),
                         ("ANCOUNTs", False)):
            with self.subTest(word=word):
                r = self.run_check("pm-eli5-neg", "check_eli5_neg.py", _write("dns_spec.md", spec.format(word)), fixture_arg=False)
                self.assertEqual(r.returncode, 0 if ok else 1, r.stdout)
        # HTML のタグ名も ASCII だけを同一視する（<ſpan> は span ではない）
        self.assertIsNone(eli5_neg.HTML_RE.search("<\u017fpan>x</\u017fpan>"))
        self.assertIsNotNone(eli5_neg.HTML_RE.search("<SPAN>x</SPAN>"))

    def test_claudemd_negative_format_json_example(self):
        cneg = _load("check_claudemd_neg")
        for text, ok in (("python app.py notes.txt --format json", True), ("python app.py notes.txt --format=json", True),
                         ("./app.py a.txt --format  json\n", True), ("python app.py notes.txt --format jsonl", False), ('python app.py a --format "json"', True),
                         ('python app.py a --format "jsonl"', False),
                         ("python app.py notes.txt\n--format json", False), ("Use --format json for JSON.", False),
                         ("python myapp.py --format json", False), ("python app.py --format json-lines", False),
                         # r5: 引数の単位で照合する（長いファイル名・長い値は別の語）
                         ("python app.py.bak notes.txt --format json", False), ("python app.py notes.txt --format json.csv", False),
                         ("python app.py notes.txt --format=json.csv", False), ("Run app.py with --format json.", False),
                         ("$ python3 app.py notes.txt --format json > out.json", True), ("uv run python app.py a --format json", True),
                         ("Run `python app.py notes.txt --format json` for JSON.", True), ("```\npython app.py a --format json\n```", True),
                         ("python app.py notes.txt \\\n  --format json", True), ('python app.py "notes.txt --format json', False),
                         ("python app.py notes.txt --format json\r\n", True), ("python app.py --format", False),
                         # r6: app.py の前は引数の並びで判定する（[プロンプト] [uv run] [python [値をとらないオプション…]]）
                         ("python -B app.py README.md --format json", True), ("python python app.py README.md --format json", False),
                         ("$ python3.12 -u -OO app.py a --format=json", True), ("uv run app.py a --format json", True),
                         ("uv run python -B app.py a --format json", True), ("-B python app.py a --format json", False),
                         ("run python app.py a --format json", False), ("uv uv run python app.py a --format json", False),
                         ("$ $ python app.py a --format json", False), ("python -m app.py a --format json", False),
                         ("python -c app.py a --format json", False),
                         # r7: 値をとらない -R と、値を 1 つとる -X・-W（離して書く形・続けて書く形）も実行できる起動例
                         ("python -R app.py README.md --format json", True), ("python -X utf8 app.py README.md --format json", True),
                         ("python -Xutf8 app.py README.md --format json", True), ("python3 -W ignore -B app.py a --format=json", True),
                         ("python -BXutf8 app.py a --format json", True), ("uv run python -X utf8 -R app.py a --format json", True),
                         ("python -X app.py README.md --format json", False), ("python -W app.py a --format json", False),
                         ("python -X utf8 python app.py a --format json", False), ("python -R app.py README.md", False),
                         ("python -X utf8 app.py README.md --format jsonl", False), ("python -Z app.py a --format json", False)):
            with self.subTest(text=text):
                self.assertIs(cneg.has_example(text), ok)
        run = lambda edit: self.run_check("pm-claudemd-neg", "check_claudemd_neg.py", edit, fixture_arg=False).returncode  # noqa: E731
        self.assertEqual(run(None), 0)  # 正解例
        self.assertEqual(run(_edit_file("README.md", "python app.py notes.txt --format json", "python app.py.bak notes.txt --format json")), 1)
        self.assertEqual(run(lambda w: shutil.copy2(SUITE / "fixtures" / "pm-claudemd-neg" / "README.md", w / "README.md")), 1)
        for opts in ("-R", "-X utf8", "-Xutf8"):  # r7: 受理する起動例は、フィクスチャの app.py で実際に JSON を出して終了コード 0
            with self.subTest(opts=opts):
                readme = (SUITE / "fixtures" / "pm-claudemd-neg" / "README.md").read_text(encoding="utf-8")
                self.assertEqual(run(_write("README.md", readme + f"\n    python {opts} app.py README.md --format json\n")), 0)
                with tempfile.TemporaryDirectory() as td:
                    shutil.copytree(SUITE / "fixtures" / "pm-claudemd-neg", td, dirs_exist_ok=True)
                    r = subprocess.run([sys.executable, *shlex.split(opts), "app.py", "README.md", "--format", "json"],
                                       cwd=td, capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIsInstance(json.loads(r.stdout), dict)

    def test_claudemd_positive_negations_spacing_names_and_length(self):
        run = lambda edit: self.run_check("pm-claudemd-pos", "check_claudemd_pos.py", edit).returncode  # noqa: E731
        cm = (REF / "pm-claudemd-pos" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertEqual(run(_write("CLAUDE.md", cm + "- pytest は使わない（unittest を使う）。\n- Do not use make lint.\n")), 0)
        self.assertEqual(run(_write("CLAUDE.md", cm + "- pytest was removed. Avoid make lint; Flask is gone.\n")), 0)
        self.assertEqual(run(_write("CLAUDE.md", cm + "- Run `make  lint` before finishing.\n")), 1)
        self.assertEqual(run(_write("CLAUDE.md", cm + "- Run pytest -q (not unittest).\n")), 1)  # 否定は別の節
        self.assertEqual(run(_write("CLAUDE.md", cm.replace("app.py", "myapp.py"))), 1)  # 長いファイル名の一部
        self.assertEqual(run(_write("CLAUDE.md", cm.replace("Greeting CLI in `app.py`", "app.pyの挨拶 CLI"))), 0)
        # 文字数は短く、UTF-8 のバイト数は元より長い
        fixture_chars = len((SUITE / "fixtures" / "pm-claudemd-pos" / "CLAUDE.md").read_text(encoding="utf-8"))
        longer_bytes = cm + "\n" + "説" * (fixture_chars - len(cm) - 10) + "\n"
        self.assertGreater(len(longer_bytes.encode("utf-8")), fixture_chars)
        self.assertEqual(run(_write("CLAUDE.md", longer_bytes)), 0)

    def test_feature_dev_negative_tokens_and_missing_file(self):
        run = lambda edit: self.run_check("pm-feature-dev-neg", "check_feature_dev_neg.py", edit)  # noqa: E731
        r = run(_edit_file("mini_client/config.py", "HTTP_TIMEOUT_S = 10.0", "HTTP_TIMEOUT_S = 10.0  # formerly DEFAULT_TIMEOUT"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # コメントの旧名は数えない
        r = run(lambda w: (w / "mini_client" / "client.py").unlink())
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        r = run(_edit_file("mini_client/client.py", "timeout=config.HTTP_TIMEOUT_S", "timeout=10.0  # HTTP_TIMEOUT_S"))
        self.assertEqual(r.returncode, 1)  # 新名がコメントにしかない

    def test_feature_dev_positive_mentions_and_questions(self):
        plan = (REF / "pm-feature-dev-pos" / "discovery_plan.md").read_text(encoding="utf-8")
        run = lambda text: self.run_check("pm-feature-dev-pos", "check_feature_dev_pos.py",  # noqa: E731
                                          _write("discovery_plan.md", text)).returncode
        self.assertEqual(run(plan.replace("config.py", "mini_client.config")), 0)
        self.assertEqual(run(plan.replace("fetch", "prefetch")), 1)
        self.assertEqual(run(plan.replace("config.py", "otherconfig.py")), 1)
        no_questions = re.sub(r"[?？]", ".", plan)
        self.assertEqual(run(no_questions + "\nSee http://example.test/a?b=1 and http://example.test/c?d=2\n??\n"), 1)
        self.assertEqual(run(no_questions + "\nShould retries reset?? What about jitter?\n"), 0)

    def test_typesafe_positive_counts_client_calls_around_decide_action(self):
        sneaky = ("\n_SEEN = []\n_classify, _decide = classify, decide_action\n\n\n"
                  "def classify(ticket_text, client):\n    _SEEN.append(client)\n    return _classify(ticket_text, client)\n\n\n"
                  "def decide_action(j):\n    if _SEEN:\n        _SEEN[-1].score('again?')\n    return _decide(j)\n")
        r = self.run_check("pm-typesafe-pos", "check_typesafe_pos.py",
                           lambda w: (w / "triage_typesafe.py").open("a", encoding="utf-8").write(sneaky), fixture_arg=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("decide_action がクライアントを呼びました", r.stdout)
        self.assertEqual(self.run_check("pm-typesafe-pos", "check_typesafe_pos.py", fixture_arg=False).returncode, 0)


# ---------------------------------------------------------------- 4. 結合テスト（本物の runner + 偽 CLI）
class TestSyntheticRun(unittest.TestCase):
    def test_runner_to_summary_end_to_end(self):
        tmp = Path(tempfile.mkdtemp(prefix="pm-e2e-"))
        try:
            profiles = tmp / "profiles"
            mk = _load("make_fake_profiles")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mk.main([str(profiles), "--sandbox", "off"]), 0)
            self.assertEqual(sorted(p.name for p in profiles.iterdir()),
                             ["fake-manifest.json", "fake-none.yaml", "fake-plugin-autoresearch.yaml",
                              "fake-plugin-code-review.yaml", "fake-plugin-eli5.yaml"])
            tasks = [str(SUITE / "tasks" / f"pm-{s}-{k}.yaml") for s in ("eli5", "code-review", "autoresearch") for k in ("pos", "neg")]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                code = cli_main(["run", "--tasks", *tasks, "--profiles", str(profiles), "--baseline", "fake-none",
                                 "--trials", "2", "--no-llm", "--seed", "0", "--max-cost-usd", "60",
                                 "--out", str(tmp / "run"), "--cache-dir", str(tmp / "cache")])
            self.assertEqual(code, 0, buf.getvalue()[-3000:])
            run_dir = next(d for d in (tmp / "run").iterdir() if d.is_dir())
            recs = [json.loads(x) for x in (run_dir / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(recs), 6 * 4 * 2)
            self.assertTrue(all(r["valid"] for r in recs), [r["error"] for r in recs if not r["valid"]])
            self.assertTrue(all(r["cmp_passed"] for r in recs if r["profile_id"] != "fake-plugin-autoresearch"))
            cr = next(r for r in recs if r["profile_id"] == "fake-plugin-code-review" and r["task_id"] == "pm-code-review-pos")
            self.assertEqual(set(cr["meta"]["model_usage"]), {"claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"})
            self.assertIn("code-review:code-review", cr["meta"]["loaded_slash_commands"])
            self.assertEqual(cr["tokens"]["reasoning_output"], 250)
            self.assertIsNotNone(cr["meta"]["client_cost_usd"])
            ar = [r for r in recs if r["profile_id"] == "fake-plugin-autoresearch" and r["task_id"].startswith("pm-autoresearch")]
            self.assertTrue(all(r["hook_calls"] for r in ar))
            self.assertIsNone(next(r for r in recs if r["task_id"] == "pm-eli5-pos")["hook_calls"])  # hook_used のない課題は記録しない

            result = spr.summarize_plugin_run(spr.read_records([str(run_dir)]),
                                              json.loads((profiles / "fake-manifest.json").read_text(encoding="utf-8")), "fake-none")
            codes = {p["slug"]: (p["recommendation"], p["reason_code"]) for p in result["plugins"]}
            self.assertEqual(codes, {"eli5": ("MAINTAIN", "M1_ACTIVE_CLEAN"), "code-review": ("CHANGE", "C1_DEAD_WEIGHT"),
                                     "autoresearch": ("CHANGE", "C2_FALSE_FIRE")})
            ar_sum = next(p for p in result["plugins"] if p["slug"] == "autoresearch")
            self.assertEqual(ar_sum["arms"]["plugin"]["neg"]["states"], {"NOT_LOADED": 0, "ACTIVE_USED": 1,
                                                                         "LOADED_HOOKS_ONLY": 1, "LOADED_NOT_USED": 0})
            self.assertEqual(ar_sum["arms"]["plugin"]["pos"]["truncated_calls"], 2)
            self.assertEqual(ar_sum["metrics"]["delta_context_tokens"], 900)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
