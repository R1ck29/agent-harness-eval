"""信頼済み作業ディレクトリと有効設定の記録を確かめる。"""
from __future__ import annotations

import json
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from harness_eval import effective
from harness_eval.adapters import ClaudeAdapter
from harness_eval.cli import main
from harness_eval.isolation import bwrap_problem
from harness_eval.runner import Runner, RunOptions
from harness_eval.spec import Grader, Profile, Task, load_profile


ROOT = Path(__file__).resolve().parents[1]
FAKE_CODEX = ROOT / "tests" / "fake_agents" / "fake_codex.py"


def _skill(base: Path, name: str, frontmatter_name: str | None = None) -> None:
    skill_dir = base / name
    skill_dir.mkdir(parents=True)
    skill_dir.joinpath("SKILL.md").write_text(
        f"---\nname: {frontmatter_name or name}\ndescription: テスト用\n---\n本文\n",
        encoding="utf-8",
    )


class TrustTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.config_dir = self.root / "home" / ".claude"
        self.workdir = self.root / "workdir"
        self.config_dir.mkdir(parents=True)
        self.workdir.mkdir()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_claude_merges_projects_and_trusts_ancestors(self) -> None:
        config = self.config_dir / ".claude.json"
        config.write_text(json.dumps({"mcpServers": {"a": {}}, "projects": {"/other": {"x": 1}}}), encoding="utf-8")

        paths = effective.seed_trust("claude_code", self.config_dir, self.workdir)

        data = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(data["mcpServers"], {"a": {}})
        self.assertEqual(data["projects"]["/other"], {"x": 1})
        for parent in (self.workdir.resolve(), *self.workdir.resolve().parents):
            self.assertTrue(data["projects"][parent.as_posix()]["hasTrustDialogAccepted"])
            self.assertIn(parent.as_posix(), paths)
        self.assertEqual(effective.seed_trust("claude_code", self.config_dir, self.workdir), paths)

    def test_claude_invalid_json_raises_clear_error(self) -> None:
        (self.config_dir / ".claude.json").write_text("{broken", encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "JSON"):
            effective.seed_trust("claude_code", self.config_dir, self.workdir)

    def test_claude_does_not_write_through_symlink(self) -> None:
        original = self.root / "original.json"
        original.write_text("{}", encoding="utf-8")
        config = self.config_dir / ".claude.json"
        try:
            config.symlink_to(original)
        except OSError as e:
            self.skipTest(f"シンボリックリンクが使えません: {e}")
        with self.assertRaisesRegex(RuntimeError, "通常ファイル"):
            effective.seed_trust("claude_code", self.config_dir, self.workdir)
        self.assertEqual(original.read_text(encoding="utf-8"), "{}")

    def test_claude_does_not_write_through_hardlink(self) -> None:
        original = self.root / "original-hard.json"
        original.write_text("{}", encoding="utf-8")
        config = self.config_dir / ".claude.json"
        try:
            os.link(original, config)
        except OSError as e:
            self.skipTest(f"ハードリンクが使えません: {e}")
        effective.seed_trust("claude_code", self.config_dir, self.workdir)
        self.assertEqual(original.read_text(encoding="utf-8"), "{}")
        self.assertIn("hasTrustDialogAccepted", config.read_text(encoding="utf-8"))

    def test_codex_adds_one_toml_project_table(self) -> None:
        config = self.config_dir / "config.toml"
        config.write_text('model = "test"', encoding="utf-8")

        self.assertEqual(effective.seed_trust("codex", self.config_dir, self.workdir), [str(self.workdir.resolve())])
        effective.seed_trust("codex", self.config_dir, self.workdir)

        header = f"[projects.{json.dumps(str(self.workdir.resolve()))}]"
        text = config.read_text(encoding="utf-8")
        self.assertEqual(text.count(header), 1)
        self.assertIn('trust_level = "trusted"', text)

    def test_profile_defaults_to_trust_and_hash_tracks_opt_out(self) -> None:
        profile = self.root / "p.yaml"
        profile.write_text("id: p\nagent: codex\n", encoding="utf-8")
        trusted = load_profile(profile)
        profile.write_text("id: p\nagent: codex\ntrust_workdir: false\n", encoding="utf-8")
        untrusted = load_profile(profile)

        self.assertTrue(trusted.trust_workdir)
        self.assertFalse(untrusted.trust_workdir)
        self.assertNotEqual(trusted.content_hash(), untrusted.content_hash())

    def test_codex_seeds_existing_project_table_without_overwriting_level(self) -> None:
        config = self.config_dir / "config.toml"
        workdir = str(self.workdir.resolve())
        header = f"[projects . '{workdir}'] # 既存の設定"
        config.write_text(f"{header}\n\n[mcp_servers.demo]\ncommand = 'demo'\n", encoding="utf-8")

        self.assertEqual(effective.seed_trust("codex", self.config_dir, self.workdir), [workdir])
        text = config.read_text(encoding="utf-8")
        self.assertIn(f'{header}\ntrust_level = "trusted"', text)
        untrusted = text.replace('"trusted"', '"untrusted"')
        config.write_text(untrusted, encoding="utf-8")

        self.assertEqual(effective.seed_trust("codex", self.config_dir, self.workdir), [])
        self.assertEqual(config.read_text(encoding="utf-8"), untrusted)


class EffectivePartsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.home = self.root / "home"
        self.workdir = self.root / "workdir"
        self.workdir.mkdir()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_expected_and_observed_claude_parts_report_only_missing(self) -> None:
        config_dir = self.home / ".claude"
        _skill(config_dir / "skills", "directory-name", "skill-name")
        _skill(self.workdir / ".claude" / "skills", "project-skill")
        (config_dir / "agents").mkdir()
        (config_dir / "agents" / "review.md").write_text("---\nname: reviewer\n---\n", encoding="utf-8")
        (config_dir / ".claude.json").write_text(json.dumps({"mcpServers": {"user": {}}}), encoding="utf-8")
        (self.workdir / ".mcp.json").write_text(json.dumps({"mcpServers": {"project": {}}}), encoding="utf-8")

        expected = effective.expected_parts("claude_code", self.home, config_dir, self.workdir, trusted=True)
        observed = effective.observed_from_init({
            "loaded_skills": ["directory-name", "plugin:project-skill"],
            "loaded_agents": ["reviewer"],
            "mcp_server_names": ["user"],
        })

        self.assertEqual(effective.missing_parts(expected, observed), {
            "skills": [], "agents": [], "mcp_servers": ["project"], "instructions": None,
        })

    def test_installed_excludes_credential_files_and_record_redacts_argv(self) -> None:
        config_dir = self.home / ".claude"
        config_dir.mkdir(parents=True)
        (config_dir / ".credentials.json").write_text("secret", encoding="utf-8")
        (config_dir / "CLAUDE.md").write_text("ルール", encoding="utf-8")
        (self.workdir / "result.txt").write_text("ok", encoding="utf-8")

        installed = effective.installed_files(self.home, self.workdir, {}, {"result.txt": "changed"})
        record = effective.record(
            agent="claude_code", cli_version="1", argv=["--config", "api_key=secret"], isolate_home=True,
            config_env="CLAUDE_CONFIG_DIR", env_set=[], env_unset=[], route_vars=[], trust_paths=[], trust_enabled=False,
            installed=installed, expected={"skills": [], "agents": [], "mcp_servers": [], "instructions": []},
            observed=None, misplaced_notes=[], stderr="directory has not been trusted",
        )

        self.assertNotIn("home/.claude/.credentials.json", installed)
        self.assertIn("home/.claude/CLAUDE.md", installed)
        self.assertIn("workdir/result.txt", installed)
        self.assertEqual(record["argv"], ["--config", "api_key=***"])
        self.assertEqual(record["trust"], {"enabled": False, "paths": []})
        self.assertEqual(record["warnings"], ["directory has not been trusted"])

    def test_redacts_json_and_authorization_from_argv(self) -> None:
        redacted = effective.redact_argv([
            "--settings", '{"api_key": "private value"}',
            "--header", "Authorization: Bearer private-value", "--api-key", "another-secret",
            "--authorization-header", "Bearer still-secret",
        ])
        self.assertEqual(redacted, [
            "--settings", '{"api_key": ***', "--header", "Authorization: ***", "--api-key", "***",
            "--authorization-header", "***",
        ])

    def test_expected_codex_mcp_skips_disabled_servers(self) -> None:
        config = self.home / ".codex"
        config.mkdir(parents=True)
        (config / "config.toml").write_text(
            "[mcp_servers.disabled]\ncommand = 'demo'\nenabled = false # 使わない\n"
            "[mcp_servers.live]\ncommand = 'demo'\n",
            encoding="utf-8",
        )
        parts = effective.expected_parts("codex", self.home, config, self.workdir, trusted=True)
        self.assertEqual(parts["mcp_servers"], [("live", "live")])

    def test_observe_codex_uses_cost_free_commands_and_returns_none_on_failure(self) -> None:
        config_dir = self.home / ".codex"
        config_dir.mkdir(parents=True)
        _skill(self.home / ".agents" / "skills", "user-skill")
        (config_dir / "AGENTS.md").write_text("USER RULE", encoding="utf-8")
        (config_dir / "config.toml").write_text("[mcp_servers.demo]\ncommand = 'demo'\n", encoding="utf-8")
        env = {"HOME": str(self.home), "CODEX_HOME": str(config_dir),
               "PATH": str(Path(sys.executable).parent), "PYTHONUTF8": "1"}
        if root := os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = root

        observed = effective.observe_codex([sys.executable, str(FAKE_CODEX)], env, self.workdir, [])

        self.assertEqual(observed["source"], "prompt_input")
        self.assertIn("user-skill", observed["skills"])
        self.assertEqual(observed["mcp_servers"], ["demo"])
        self.assertIn("USER RULE", observed["instructions_text"])
        self.assertIsNone(effective.observe_codex(["missing-command"], env, self.workdir, []))

    def test_codex_forwards_config_flags_and_handles_mcp_probe_failure(self) -> None:
        extra = ["--profile", "eval", "--config=foo=true", "-m", "model", "--ephemeral"]
        with mock.patch("harness_eval.effective.subprocess.run") as run:
            run.side_effect = [mock.Mock(returncode=0, stdout="[]"), mock.Mock(returncode=1, stdout="")]
            self.assertIsNone(effective.observe_codex(["codex"], {}, self.workdir, extra))
        prefix = ["codex", "--profile", "eval", "-m", "model"]
        self.assertEqual(run.call_args_list[0].args[0], prefix + ["debug", "prompt-input", "--config=foo=true"])
        self.assertEqual(run.call_args_list[1].args[0], prefix + ["mcp", "list", "--json", "--config=foo=true"])


class EffectiveRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)

    def _runner(self, agent: str, **kwargs) -> tuple[Runner, Task, Profile]:
        script = FAKE_CODEX if agent == "codex" else FAKE_CODEX.with_name("fake_claude.py")
        profile = Profile("p", agent, self.root / "p.yaml", executable=[sys.executable, str(script)], **kwargs)
        task = Task("t", "17 × 23", self.root / "t.yaml", graders=[Grader("regex", {"pattern": "391"})])
        runner = Runner([task], [profile], RunOptions(use_cache=False, llm=False, ledger=self.root / "spend.jsonl"),
                        self.root / "results")
        return runner, task, profile

    @unittest.skipUnless(sys.platform.startswith("linux") and bwrap_problem() is None, "bwrap が使えない")
    def test_codex_observation_and_solver_bwrap_both_run(self) -> None:
        runner, task, profile = self._runner("codex", sandbox="bwrap")
        with mock.patch("harness_eval.runner.effective.observe_codex", wraps=effective.observe_codex) as observe:
            rec, failures = runner._execute(task, profile, 1, "key")

        self.assertEqual(failures, [])
        self.assertTrue(rec.passed, rec.error)
        self.assertEqual(rec.meta["sandbox"], "bwrap")
        self.assertEqual(observe.call_args.args[0], profile.executable)
        self.assertEqual(rec.effective["observed"]["source"], "prompt_input")
        self.assertEqual(json.loads((Path(rec.trial_dir) / "effective_config.json").read_text(encoding="utf-8")), rec.effective)

    def test_log_overflow_keeps_effective_record_and_trust_opt_out(self) -> None:
        runner, task, profile = self._runner("claude_code", sandbox="off", trust_workdir=False)
        with mock.patch("harness_eval.runner._SOLVER_LOG_LIMIT", 1):
            rec, failures = runner._execute(task, profile, 1, "key")

        self.assertEqual(failures, [])
        self.assertEqual(rec.error["type"], "log_overflow")
        self.assertEqual(rec.effective["trust"], {"enabled": False, "paths": []})
        self.assertEqual(json.loads((Path(rec.trial_dir) / "effective_config.json").read_text(encoding="utf-8")), rec.effective)


class EffectiveCLITest(unittest.TestCase):
    def setUp(self) -> None:
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        _skill(self.root / "skills", "placed-skill")
        self.profile = self.root / "p.yaml"
        self.profile.write_text(
            "id: p\nagent: claude_code\nsandbox: off\ninherit_env: [FAKE_DROP_SKILLS]\n"
            f"executable: {json.dumps([sys.executable, str(FAKE_CODEX.with_name('fake_claude.py'))])}\n"
            "install:\n  - copy: skills\n    to: '{config_dir}/skills'\n",
            encoding="utf-8",
        )

    def _cli(self, command: str, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = main([command, "--out", str(self.root / "results"), "--profiles", str(self.profile), *extra])
        return code, out.getvalue()

    def test_doctor_live_reports_missing_even_when_agent_answers_ok(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_DROP_SKILLS": ""}):
            code, out = self._cli("doctor", "--live")
        self.assertEqual(code, 0, out)
        self.assertIn("最小試行: OK", out)
        with mock.patch.dict(os.environ, {"FAKE_DROP_SKILLS": "1"}):
            code, out = self._cli("doctor", "--live")
        self.assertEqual(code, 1, out)
        self.assertIn("最小試行: OK", out)
        self.assertIn("NG: 置いたのに読み込まれなかった skills: placed-skill", out)

    def test_run_warns_and_report_counts_missing_without_affecting_pass(self) -> None:
        task = self.root / "t.yaml"
        task.write_text("id: t\nprompt: 17 × 23\ngraders: [{type: regex, pattern: '391'}]\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"FAKE_DROP_SKILLS": "1"}):
            code, out = self._cli("run", "--tasks", str(task), "--no-cache", "--no-llm", "--trials", "1", "--keep", "none")
        self.assertEqual(code, 0, out)
        self.assertIn("1/1 試行で、置いた部品が読み込まれていません", out)
        run_dir = next((self.root / "results").glob("*/summary.json")).parent
        report = (run_dir / "report.html").read_text(encoding="utf-8")
        self.assertIn("読み込まれなかった部品", report)
        self.assertIn("placed-skill (1)", report)
        rec = json.loads((run_dir / "trials.jsonl").read_text(encoding="utf-8"))
        self.assertTrue(rec["passed"])
        self.assertTrue((Path(rec["trial_dir"]) / "effective_config.json").is_file())


class AdapterTest(unittest.TestCase):
    def test_claude_429_with_usage_text_is_not_retried(self) -> None:
        lines = [json.dumps({
            "type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
            "result": "You've hit your usage limit. Try again later.",
        })]

        self.assertEqual(ClaudeAdapter(executable=["claude"]).parse(lines).error_type, "usage_limit")

    def test_claude_init_keeps_mcp_names_without_status(self) -> None:
        lines = [json.dumps({"type": "system", "subtype": "init", "mcp_servers": [{"name": "demo", "status": "ready"}]})]

        self.assertEqual(ClaudeAdapter(executable=["claude"]).parse(lines).meta["mcp_server_names"], ["demo"])


if __name__ == "__main__":
    unittest.main()
