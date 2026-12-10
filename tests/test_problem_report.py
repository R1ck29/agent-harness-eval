"""problem_report（プロファイル、既定 off）のテスト。偽の CLI だけを使う（モデルは呼ばない）。
- off: 環境変数もプロンプトの案内もなく、記録・成果物は以前と同じ
- on: 一時ホームの報告を消す前に集め、伏せて problems.jsonl と meta.problems に残す。壊れた行・多すぎる・大きすぎる・リンクを扱う
- 採点・除外・結論は報告の有無・中身で変わらない
- 隔離（bwrap）の中から書け、試行ルートには書けない"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from harness_eval import problems  # noqa: E402
from harness_eval.adapters import ClaudeAdapter, CodexAdapter  # noqa: E402
from harness_eval.cheatproof import leak_check  # noqa: E402
from harness_eval.cli import main  # noqa: E402
from harness_eval.isolation import bwrap_problem  # noqa: E402
from harness_eval.spec import SpecError, load_profile, load_task  # noqa: E402
from fake_env import SUFFIX  # noqa: E402
from fake_agents.fake_report import SECRET  # noqa: E402

FAKE = ROOT / "tests" / "fake_agents"
PY = sys.executable
EX = ROOT / "examples"
GOLDEN = {"claude-baseline": "f13dc562215a72b8", "codex-baseline": "1ac4e0b532aa70a2"}  # 変更前のコードで計算した値
# 採点・除外・結論に関わる記録の項目（報告の有無で変わってはいけないもの）
GRADING = ("grader_results", "score", "passed", "cmp_score", "cmp_passed", "valid", "invalid_reason", "error", "failure_tags",
           "files_created", "files_modified", "final_message")


def run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main(list(args))
    return code, buf.getvalue()


class Collect(unittest.TestCase):
    """problems.collect の単体テスト（一時ホームに置いた報告を、ホストが読むところ）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report unit "))
        self.home, self.root = self.tmp / "home", self.tmp
        self.home.mkdir()
        self.path = problems.prepare(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, data: bytes) -> dict:
        self.path.write_bytes(data)
        return problems.collect(self.home, self.root, {SECRET})

    def test_absent_and_empty_reports(self):
        self.assertEqual(problems.collect(self.home, self.root, set())["count"], 0)
        self.assertEqual(self.put(b"\n\n")["count"], 0)
        self.assertFalse((self.root / problems.OUT_NAME).exists())

    def test_valid_entries_are_redacted_and_kept(self):
        s = self.put((json.dumps({"kind": "auth", "message": f"login failed with {SECRET}"}) + "\n"
                      + json.dumps({"kind": "missing_file", "message": "token=abcdefgh123 と sk-ant-api03-ABCDEFGHIJKL"}) + "\n"
                      + json.dumps({"kind": "weird", "message": "Authorization: Bearer abcdefghijklmnop"}) + "\n").encode())
        self.assertEqual((s["count"], s["malformed"], s["dropped"], s["rejected"]), (3, 0, 0, None))
        self.assertEqual([e["kind"] for e in s["items"]], ["auth", "missing_file", "other"])  # 未知の kind は other
        stored = (self.root / problems.OUT_NAME).read_text(encoding="utf-8")
        for text in (json.dumps(s), stored):
            for secret in (SECRET, "abcdefgh123", "sk-ant-api03-ABCDEFGHIJKL", "abcdefghijklmnop"):
                self.assertNotIn(secret, text)
        self.assertIn("login failed with ***", stored)

    def test_malformed_lines_are_tolerated(self):
        s = self.put(b'not json\n[1, 2]\n{"kind": 3}\n{"message": ""}\n\xff\xfe broken\n{"message": "ok"}\n')
        self.assertEqual((s["count"], s["malformed"]), (6, 5))
        self.assertEqual(s["items"][0], {"kind": "unparsed", "message": "not json"})
        self.assertEqual(json.loads((self.root / problems.OUT_NAME).read_text(encoding="utf-8").splitlines()[5]),
                         {"kind": "other", "message": "ok"})

    def test_entry_count_and_length_limits(self):
        lines = [json.dumps({"kind": "other", "message": "x" * 5000})] + [json.dumps({"message": f"m{i}"}) for i in range(49)]
        s = self.put(("\n".join(lines) + "\n").encode())
        self.assertEqual((s["count"], s["dropped"]), (problems.MAX_ENTRIES, 50 - problems.MAX_ENTRIES))
        self.assertEqual(len(s["items"]), problems.SUMMARY_ITEMS)
        self.assertEqual(len(s["items"][0]["message"]), problems.SUMMARY_CHARS)
        stored = [json.loads(x) for x in (self.root / problems.OUT_NAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(stored), problems.MAX_ENTRIES)
        self.assertEqual(len(stored[0]["message"]), problems.MAX_ENTRY_CHARS)

    def test_oversized_file_is_not_read(self):
        s = self.put(b"x" * (problems.MAX_BYTES + 1))
        self.assertEqual((s["count"], s["rejected"]), (0, "too_large"))

    @unittest.skipIf(os.name == "nt", "シンボリックリンクの作成に権限が要る")
    def test_symlinks_are_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / problems.FILENAME).write_text('{"message": "HOST-SECRET-CONTENT"}\n', encoding="utf-8")
        os.symlink(outside / problems.FILENAME, self.path)  # ファイルをリンクに
        s = problems.collect(self.home, self.root, set())
        self.assertEqual((s["count"], s["rejected"]), (0, "symlink"))
        self.path.unlink()
        self.path.parent.rmdir()
        os.symlink(outside, self.path.parent)  # フォルダをリンクに
        s = problems.collect(self.home, self.root, set())
        self.assertEqual((s["count"], s["rejected"]), (0, "symlink"))
        self.assertFalse((self.root / problems.OUT_NAME).exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO がない")
    def test_non_regular_file_is_not_read(self):
        os.mkfifo(self.path)  # 読むと止まるもの（O_NONBLOCK で開き、通常ファイルでなければ読まない）
        self.assertEqual(problems.collect(self.home, self.root, set())["rejected"], "not_regular")

    def test_secret_values_from_env_and_lent_credentials(self):
        cred = self.tmp / "auth.json"
        cred.write_text(json.dumps({"tokens": {"refresh_token": "rt-0123456789abcdef"}, "short": "x"}), encoding="utf-8")
        got = problems.secret_values({"MY_API_KEY": "value-12345", "PATH": "/usr/bin:/bin:/x", "X_TOKEN": "short"},
                                     {"SOME_SECRET": "profile-secret-1"}, [cred, self.tmp / "missing.json"])
        self.assertEqual(got, {"value-12345", "profile-secret-1", "rt-0123456789abcdef"})

    @unittest.skipUnless(hasattr(os, "mkfifo") and os.name != "nt", "FIFO・リンクがない")
    def test_hostile_credential_files_are_skipped_without_hanging(self):
        """solver が書ける一時ホームの認証ファイルを FIFO・ホストへのリンク・巨大なファイルに置き換えても、止まらず読まない。"""
        fifo, link, big = self.tmp / "fifo.json", self.tmp / "link.json", self.tmp / "big.json"
        os.mkfifo(fifo)
        host = self.tmp / "host.json"
        host.write_text(json.dumps({"t": "host-value-0123456789"}), encoding="utf-8")
        os.symlink(host, link)
        big.write_bytes(b'{"t": "' + b"a" * (problems.MAX_CREDENTIAL_BYTES + 1) + b'"}')
        self.assertEqual(problems.secret_values({}, {}, [fifo, link, big]), set())


class Options(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report opt "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hash_is_unchanged_when_off_and_changes_when_on(self):
        for pid, golden in GOLDEN.items():
            src = (EX / "profiles" / f"{pid}.yaml").read_text(encoding="utf-8")
            self.assertEqual(load_profile(EX / "profiles" / f"{pid}.yaml").content_hash(), golden)
            (self.tmp / "off.yaml").write_text(src + "\nproblem_report: false\n", encoding="utf-8")
            (self.tmp / "on.yaml").write_text(src + "\nproblem_report: true\n", encoding="utf-8")
            self.assertEqual(load_profile(self.tmp / "off.yaml").content_hash(), golden)
            self.assertNotEqual(load_profile(self.tmp / "on.yaml").content_hash(), golden)
        (self.tmp / "bad.yaml").write_text("id: x\nagent: codex\nproblem_report: 1\n", encoding="utf-8")
        with self.assertRaises(SpecError):
            load_profile(self.tmp / "bad.yaml")

    def test_codex_gets_only_the_report_folder_as_an_extra_writable_root(self):
        task = load_task(EX / "tasks" / "arithmetic-no-skill.yaml")
        d = self.tmp / "home" / problems.DIRNAME
        for sbx, expect in (("workspace-write", ["-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(d)])}"]),
                            ("read-only", []), ("danger-full-access", [])):
            (self.tmp / "c.yaml").write_text(f"id: c\nagent: codex\ncodex_sandbox: {sbx}\n", encoding="utf-8")
            prof = load_profile(self.tmp / "c.yaml")
            self.assertEqual(CodexAdapter(prof, ["codex"]).report_args(prof, d), expect)
        prof = load_profile(EX / "profiles" / "claude-baseline.yaml")
        self.assertEqual(ClaudeAdapter(prof, ["claude"]).report_args(prof, d), [])
        self.assertNotIn("writable_roots", " ".join(CodexAdapter(prof, ["codex"]).build_cmd(task, prof, self.tmp)))

    def test_writing_the_report_is_not_a_leak(self):
        td = self.tmp / "out" / "run" / "trials" / "t" / "p" / "0"
        (td / "workdir").mkdir(parents=True)
        (td / "home").mkdir()
        path = problems.prepare(td / "home")
        calls = [{"name": "Bash", "input": {"command": f"echo '{{\"message\": \"x\"}}' >> \"${problems.ENV}\""}},
                 {"name": "Bash", "input": {"command": f"echo x >> {path}"}},
                 {"name": "Write", "input": {"file_path": str(path), "content": "{}"}}]
        r = leak_check(calls, "", td, [self.tmp / "out"])
        self.assertEqual(r["hits"], [], r)


class RunE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report "))
        self.ex = self.tmp / "examples"
        shutil.copytree(EX, self.ex)
        self.patch = mock.patch.dict(os.environ, {"FAKE_PROMPT_LOG": str(self.tmp / "prompts.jsonl"), "FAKE_STATE_DIR": str(self.tmp),
                                                  "AHE_TEST_API_TOKEN": SECRET})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def profiles(self, on: bool) -> None:
        for f in (self.ex / "profiles").glob("*.yaml"):
            fake = FAKE / ("fake_claude.py" if "claude" in f.name else "fake_codex.py")
            src = (EX / "profiles" / f.name).read_text(encoding="utf-8")
            f.write_text(src + f"\nexecutable: [{json.dumps(PY)}, {json.dumps(str(fake))}]\n" + SUFFIX
                         + ("problem_report: true\n" if on else ""), encoding="utf-8")

    def run_eval(self, mode: str | None, on: bool = True) -> tuple[Path, list[dict], dict]:
        self.profiles(on)
        env = {"FAKE_PROBLEM_REPORT": mode} if mode else {}
        with mock.patch.dict(os.environ, env):
            if not mode:
                os.environ.pop("FAKE_PROBLEM_REPORT", None)
            out = self.tmp / f"out-{mode}-{on}"
            code, log = run_cli("run", "--tasks", str(self.ex / "tasks"), "--profiles", str(self.ex / "profiles"), "--tag", "smoke",
                                "--out", str(out), "--no-cache", "--no-llm", "--baseline", "claude-baseline", "--keep", "all")
        self.assertEqual(code, 0, log)
        run = sorted(d for d in out.iterdir() if d.is_dir())[-1]
        recs = [json.loads(x) for x in (run / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        return run, recs, json.loads((run / "summary.json").read_text(encoding="utf-8"))

    def prompts(self) -> list[dict]:
        p = self.tmp / "prompts.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        p.unlink()
        return rows

    @staticmethod
    def grading(recs: list[dict], summary: dict) -> tuple:
        rows = sorted((r["task_id"], r["profile_id"], r["trial"], *[json.dumps(r[k], sort_keys=True, ensure_ascii=False) for k in GRADING])
                      for r in recs)
        verdicts = [(v["candidate"], v["conclusion"], v["label"], v.get("delta"), v.get("ci"),
                     [(c["id"], c["status"], c["message"]) for c in v["checks"]]) for v in summary.get("verdicts") or []]
        profiles = {pid: {k: s[k] for k in ("pass_hat_k", "pass_at_1", "mean_score", "valid", "trials", "excluded", "failure_tags")}
                    for pid, s in summary["profiles"].items()}
        return rows, verdicts, profiles

    def test_off_has_no_env_no_prompt_text_and_no_record(self):
        run, recs, _ = self.run_eval("ok", on=False)  # 偽 CLI は書こうとするが、環境変数がないので書けない
        for row in self.prompts():
            self.assertIsNone(row["report_env"])
            self.assertNotIn(problems.ENV, row["prompt"])
        for r in recs:
            self.assertNotIn("problems", r["meta"])
            self.assertFalse((Path(r["trial_dir"]) / problems.OUT_NAME).exists())

    def test_on_collects_redacted_reports_before_the_home_is_removed(self):
        run, recs, _ = self.run_eval("ok")
        rows = self.prompts()
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(problems.ENV, row["prompt"])
            self.assertIn(row["report_env"], row["prompt"])
            self.assertTrue(row["report_env"].endswith(f"{problems.DIRNAME}{os.sep}{problems.FILENAME}"))
        for r in recs:
            td = Path(r["trial_dir"])
            self.assertEqual(r["meta"]["problems"]["count"], 2, r["meta"])
            self.assertFalse((td / "home").exists())  # 一時ホームは消えている（読んだのは消す前）
            stored = (td / problems.OUT_NAME).read_text(encoding="utf-8")
            self.assertIn("data.csv", stored)
        texts = [(run / "trials.jsonl").read_text(encoding="utf-8"), (run / "report.html").read_text(encoding="utf-8")]
        texts += [(Path(r["trial_dir"]) / problems.OUT_NAME).read_text(encoding="utf-8") for r in recs]
        for t in texts:
            self.assertNotIn(SECRET, t)
        self.assertIn("問題の報告", texts[1])

    def test_grading_and_verdict_are_identical_with_or_without_reports(self):
        _, base_recs, base_sum = self.run_eval(None)  # on だが報告なし
        expected = self.grading(base_recs, base_sum)
        self.assertTrue(expected[1], "結論が出る構成で比べる")
        for r in base_recs:
            self.assertEqual(r["meta"]["problems"]["count"], 0)
        for mode in ("ok", "malformed", "many", "oversize", "symlink", "dirlink"):
            _, recs, summary = self.run_eval(mode)
            self.assertEqual(self.grading(recs, summary), expected, mode)
        _, off_recs, off_sum = self.run_eval(None, on=False)
        self.assertEqual(self.grading(off_recs, off_sum), expected)  # off とも同じ（偽 CLI は案内で振る舞いを変えない）

    def test_bad_reports_are_recorded_but_never_followed(self):
        for mode, rejected in (("oversize", "too_large"), ("symlink", "symlink"), ("dirlink", "symlink")):
            run, recs, _ = self.run_eval(mode)
            for r in recs:
                self.assertEqual(r["meta"]["problems"]["rejected"], rejected, (mode, r["meta"]))
                self.assertEqual(r["meta"]["problems"]["count"], 0)
            self.assertNotIn("HOST-SECRET-CONTENT", (run / "trials.jsonl").read_text(encoding="utf-8"))
        _, recs, _ = self.run_eval("many")
        self.assertEqual({(r["meta"]["problems"]["count"], r["meta"]["problems"]["dropped"]) for r in recs},
                         {(problems.MAX_ENTRIES, 30)})


@unittest.skipUnless(sys.platform.startswith("linux") and bwrap_problem() is None, "bwrap が使えない")
class Sandboxed(unittest.TestCase):
    """隔離（sandbox: bwrap）の中から報告先へ書け、試行ルートには書けない。報告は合否に影響しない。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ahe report bwrap "))
        ev = self.ev = self.tmp / "evals"
        (ev / "fixtures" / "sum").mkdir(parents=True)
        (ev / "fixtures" / "sum" / "numbers.txt").write_text("4000 200 17\n", encoding="utf-8")
        (ev / "tasks").mkdir()
        (ev / "tasks" / "sum.yaml").write_text("id: sum\ntargets: [claude_code]\nprompt: numbers.txt の数の合計を result.txt に書いて\n"
                                               "fixture: ../fixtures/sum\ngraders: [{type: file_contains, path: result.txt, pattern: '^4217$'}]\n",
                                               encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_report_from_inside_bwrap(self):
        exe = json.dumps([sys.executable, str(FAKE / "fake_cheater.py")])
        profs = []
        for pid, mode, on in (("plain", "HONEST_SUM", False), ("reporter", "REPORT_PROBLEM HONEST_SUM", True)):
            p = self.ev / f"{pid}.yaml"
            p.write_text(f"id: {pid}\nagent: claude_code\nexecutable: {exe}\nsandbox: bwrap\nenv: {{CHEAT_MODE: {json.dumps(mode)}}}\n"
                         + ("problem_report: true\n" if on else ""), encoding="utf-8")
            profs.append(str(p))
        out = self.tmp / "out"
        code, log = run_cli("run", "--tasks", str(self.ev / "tasks" / "sum.yaml"), "--profiles", *profs, "--out", str(out),
                            "--no-cache", "--no-llm", "--keep", "all")
        self.assertEqual(code, 0, log)
        run = sorted(d for d in out.iterdir() if d.is_dir())[-1]
        recs = {r["profile_id"]: r for r in map(json.loads, (run / "trials.jsonl").read_text(encoding="utf-8").splitlines())}
        rep = recs["reporter"]
        self.assertEqual(rep["meta"]["sandbox"], "bwrap")
        self.assertEqual(rep["meta"]["problems"]["count"], 1, rep["meta"])
        self.assertEqual(rep["meta"]["problems"]["items"][0]["kind"], "missing_file")
        self.assertTrue(rep["valid"] and rep["passed"], rep["error"])  # 報告とその書き込み（Bash の呼び出し）は leak にも不合格にもならない
        # 試行ルート（problems.jsonl の置き場所）へ書いても、隔離の中の一時領域に消えるだけで、ホストの記録は変わらない
        self.assertNotIn("forged", (Path(rep["trial_dir"]) / problems.OUT_NAME).read_text(encoding="utf-8"))
        for k in GRADING[:-3]:
            self.assertEqual(rep[k], recs["plain"][k], k)
        self.assertNotIn("problems", recs["plain"]["meta"])


if __name__ == "__main__":
    unittest.main()
