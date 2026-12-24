"""E2E テスト: 偽の claude / codex CLI を使い、CLI 経由で実行〜集計〜ゲートまで通す。"""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from harness_eval.cli import main  # noqa: E402
from harness_eval.runner import Runner  # noqa: E402
from fake_env import FAKE_VARS, SUFFIX  # noqa: E402

FAKE = ROOT / "tests" / "fake_agents"


_STOPPED_STATES = ("Z", "X", "x")  # /proc/<pid>/stat の状態: ゾンビ（回収待ち）・回収中（X。古いカーネルは x）


def _alive(pid: int) -> bool:
    """pid のプロセスが動いている（終わって回収待ち・回収中のものは止まったとみなす）。
    止まったプロセスは Z → X（回収中）→ 消える と進み、回収は親（孤児なら init）がいつしてもよい。どの時点で見ても「止まった」と
    答えるように、/proc の状態を先に読み（Z・X は止まった）、読めないとき（/proc がない macOS・読む前や読む途中で回収された）
    だけ、そのあとに送るシグナル 0 で決める（先にシグナル 0 で確かめてから /proc を読むと、間に回収されたとき読み取りが失敗し、
    止まったものを「生きている」と誤る）。"""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in _STOPPED_STATES
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _killpg(pgid) -> None:
    try:
        os.killpg(int(pgid), signal.SIGKILL)
    except (OSError, TypeError, ValueError):
        pass


def _logged_pids(pid_log: Path) -> list:
    """pid_log の各行の pid。読めない行（書きかけの末尾・JSON のオブジェクトでない）は飛ばす（ほかの行の後始末を止めない）。"""
    try:
        lines = pid_log.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row.get("pid"))
    return out


@contextlib.contextmanager
def reap_on_failure(proc, pid_log: Path):
    """本体（アサーションを含む）が失敗したら、ハーネス（proc。別セッションで起動したもの）のプロセスグループと、pid_log
    （偽 CLI が 1 行 1 件の JSON で pid を残す）に記録された偽 CLI（別セッションのリーダー）のプロセスグループを止めてから失敗を
    伝える。ハーネスを先に止め（ログへの書き込みも止まる）、ログは行ごとに読む（書きかけの行があっても残りを止め、元の失敗を伝える）。
    成功したときは止めない（止まったことを確かめた pid が再利用されていても、別のプロセスを止めないため）。"""
    try:
        yield
    except BaseException:
        _killpg(proc.pid)
        for pgid in _logged_pids(pid_log):
            _killpg(pgid)
        with contextlib.suppress(Exception):
            proc.communicate(timeout=10)
        raise


def run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main(list(args))
    return code, buf.getvalue()


# reap_on_failure の確認用の「ハーネス」: 別セッションの偽 CLI（pid を記録）と、同じグループの子を起動し、偽 CLI を止めずに
# 抜ける（exit）か、動き続ける（stay）
_FAKE_HARNESS = """
import json, subprocess, sys, time
log, child_file, mode = sys.argv[1:]
sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
fake = subprocess.Popen(sleep, start_new_session=True)
child = subprocess.Popen(sleep)
open(log, "a").write(json.dumps({"pid": fake.pid}) + "\\n")
open(child_file, "w").write(str(child.pid))
if mode.startswith("tail:"):  # ログの末尾に読めない行（書きかけの行など）を残して動き続ける
    open(log, "a").write(mode[5:])
if mode == "stay" or mode.startswith("tail:"):
    time.sleep(60)
"""


# /proc でゾンビを見分けられ、ゾンビを回収せずに作れる（waitid の WNOWAIT）環境（Linux。macOS は /proc も waitid もない）
_PROC_ZOMBIES = os.path.isdir("/proc/self") and hasattr(os, "waitid") and hasattr(os, "WNOWAIT")


@unittest.skipIf(os.name == "nt", "シグナル 0 で生存を確かめるため POSIX のみ")
class Alive(unittest.TestCase):
    """_alive の判定。ゾンビは親（孤児なら init）がいつ回収してもよいので、回収が観測と観測の間に起きても「生きている」と言わない
    （CI の ReapOnFailure のフレーク: 回収済みの pid を「残っている」と報告した）。回収の時点を各すき間に固定して決定的に確かめる。"""

    def zombie(self) -> subprocess.Popen:
        """終わったが回収していない子（ゾンビ）。回収は p.wait() で、テストが選んだ時点に行う。_PROC_ZOMBIES の環境でだけ使う。"""
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(p.wait)
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)  # 終わるまで待つ（回収はしない）
        return p

    def live(self) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    @staticmethod
    def reaped() -> int:
        """終わって回収済みの子の pid。"""
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    @unittest.skipUnless(_PROC_ZOMBIES, "/proc でゾンビを見分ける環境（Linux）のみ")
    def test_zombie_reaped_between_observations_is_not_alive(self):
        """_alive が使う観測（os.kill(pid, 0) と /proc/<pid>/stat の読み取り）の、前・間・途中・後のどこで回収されても False。"""
        real_kill, real_read = os.kill, Path.read_text
        for point in ("before", "after_kill", "after_open", "after_read"):
            with self.subTest(reaped=point):
                p = self.zombie()
                stat = f"/proc/{p.pid}/stat"

                def kill(pid, sig, p=p, point=point):
                    real_kill(pid, sig)
                    if point == "after_kill" and pid == p.pid:
                        p.wait()

                def read_text(path, *args, p=p, point=point, stat=stat, **kwargs):
                    if str(path) == stat and point == "after_open":
                        with open(path) as f:  # 開いたあと、読む前に回収される（読み取りは ESRCH）
                            p.wait()
                            return f.read()
                    text = real_read(path, *args, **kwargs)
                    if str(path) == stat and point == "after_read":
                        p.wait()
                    return text

                if point == "before":
                    p.wait()
                with mock.patch.object(os, "kill", kill), mock.patch.object(Path, "read_text", read_text):
                    self.assertFalse(_alive(p.pid))
                if point != "after_kill":  # /proc で答えが出るならシグナル 0 は送らなくてよい（そのフックは呼ばれない）
                    self.assertIsNotNone(p.returncode)  # /proc の読み取りの途中・後の回収は本当に起きた（フックが空振りしていない）

    @unittest.skipUnless(_PROC_ZOMBIES, "/proc でゾンビを見分ける環境（Linux）のみ")
    def test_process_being_reaped_is_not_alive(self):
        """回収中（状態 X）の一瞬はシグナル 0 も届くが、止まっている。X の行を読んだときに回収が終わっていなくても False。
        （カーネルをこの状態で止めることはできないので、ゾンビの本物の stat の状態だけを X に置き換えて確かめる）"""
        real_read = Path.read_text
        p = self.zombie()
        stat = f"/proc/{p.pid}/stat"

        def being_reaped(path, *args, **kwargs):
            text = real_read(path, *args, **kwargs)
            if str(path) != stat:
                return text
            head, tail = text.rsplit(")", 1)
            self.assertEqual(tail.split()[0], "Z")
            return head + ")" + tail.replace(" Z ", " X ", 1)

        with mock.patch.object(Path, "read_text", being_reaped):
            self.assertFalse(_alive(p.pid))

    @unittest.skipUnless(_PROC_ZOMBIES, "/proc でゾンビを見分ける環境（Linux）のみ")
    def test_zombie_is_not_alive(self):
        self.assertFalse(_alive(self.zombie().pid))

    def test_live_process_is_alive_and_reaped_one_is_not(self):
        self.assertTrue(_alive(self.live().pid))
        self.assertFalse(_alive(self.reaped()))

    def test_without_procfs_falls_back_to_the_signal(self):
        """/proc がない環境（macOS）: 読み取りが FileNotFoundError なら、シグナル 0 が届くかで決める。"""
        def no_procfs(path, *args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", str(path))

        live, gone = self.live(), self.reaped()
        with mock.patch.object(Path, "read_text", no_procfs):
            self.assertTrue(_alive(live.pid))
            self.assertFalse(_alive(gone))


@unittest.skipIf(os.name == "nt", "プロセスグループを使うため POSIX のみ")
class ReapOnFailure(unittest.TestCase):
    """Ctrl-C のテストの後始末: 検証のアサーションで失敗しても、ハーネスと偽 CLI のプロセスを残さない。"""

    def start(self, mode: str) -> tuple[subprocess.Popen, Path, list[int]]:
        tmp = Path(tempfile.mkdtemp(prefix="he reap "))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        log, child = tmp / "argv.jsonl", tmp / "child.pid"
        proc = subprocess.Popen([sys.executable, "-c", _FAKE_HARNESS, str(log), str(child), mode],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        deadline = time.monotonic() + 20
        while not (log.exists() and child.exists() and child.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        pids = [json.loads(log.read_text().splitlines()[0])["pid"], int(child.read_text())]
        if mode == "exit":
            proc.wait(timeout=10)  # ハーネスは偽 CLI を止めずに先に抜けた
        return proc, log, pids

    @staticmethod
    def kill_groups(proc: subprocess.Popen, pgids: list[int]) -> None:
        for pgid in pgids:
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
        proc.communicate()

    def assert_gone(self, pids: list[int]) -> None:
        deadline = time.monotonic() + 5  # 親が抜けたあと init が回収するまで少し待つ
        while any(map(_alive, pids)) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([p for p in pids if _alive(p)], [])

    def test_assertion_failure_kills_the_harness_and_fake_cli_groups(self):
        for mode in ("exit", "stay"):
            with self.subTest(mode=mode):
                proc, log, pids = self.start(mode)
                self.assertTrue(all(map(_alive, pids)))
                with self.assertRaises(AssertionError):
                    with reap_on_failure(proc, log):
                        self.assertEqual(proc.returncode, 130)  # 検証の失敗（communicate のあとのアサーション）
                self.assert_gone(pids + ([proc.pid] if mode == "stay" else []))
                self.assertIsNotNone(proc.returncode)

    def test_truncated_pid_log_still_kills_everything_and_keeps_the_failure(self):
        """pid のログの末尾に書きかけの行（または JSON のオブジェクトでない行）があっても、ハーネスと記録できた偽 CLI を止め、
        元のアサーションの失敗を伝える（JSONDecodeError などで置き換えない）。"""
        for tail in ('{"pid": ', '7\n'):
            with self.subTest(tail=tail):
                proc, log, pids = self.start("tail:" + tail)
                deadline = time.monotonic() + 20
                while not log.read_text().endswith(tail) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(log.read_text().endswith(tail))
                self.assertTrue(all(map(_alive, [proc.pid, *pids])))
                with self.assertRaises(AssertionError):
                    with reap_on_failure(proc, log):
                        self.assertEqual(proc.returncode, 130)
                self.assert_gone([proc.pid, *pids])
                self.assertIsNotNone(proc.returncode)

    def test_success_leaves_processes_alone(self):
        proc, log, pids = self.start("stay")
        self.addCleanup(self.kill_groups, proc, [proc.pid, pids[0]])
        with reap_on_failure(proc, log):
            pass
        self.assertTrue(all(map(_alive, [proc.pid, *pids])))


class E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he eval "))  # 空白を含むパスでも壊れないこと（Windows のユーザー名など）
        ex = self.tmp / "examples"
        shutil.copytree(ROOT / "examples", ex)
        # 実物の代わりに偽 CLI を使うようプロファイルを書き換える
        for f in (ex / "profiles").glob("*.yaml"):
            fake = FAKE / ("fake_claude.py" if "claude" in f.name else "fake_codex.py")
            f.write_text(f.read_text(encoding="utf-8") + f"\nexecutable: [{json.dumps(sys.executable)}, {json.dumps(str(fake))}]\n" + SUFFIX,
                         encoding="utf-8")
        self.ex = ex
        self.out = self.tmp / "results"
        self.cache = self.tmp / "cache"
        self.argv_log = self.tmp / "argv.jsonl"
        os.environ["FAKE_ARGV_LOG"] = str(self.argv_log)
        os.environ["FAKE_STATE_DIR"] = str(self.tmp)

    def tearDown(self):
        os.environ.pop("FAKE_ARGV_LOG", None)
        os.environ.pop("FAKE_STATE_DIR", None)
        os.environ.pop("FAKE_JUDGE_FAIL", None)

    def runs(self) -> list[Path]:
        """実行ごとのフォルダ（results/ 直下の spend.jsonl などは除く）。"""
        return sorted(d for d in self.out.iterdir() if d.is_dir())

    def run_eval(self, *extra) -> tuple[int, str, dict, list]:
        args = ["run", "--tasks", str(self.ex / "tasks"), "--profiles", str(self.ex / "profiles"),
                "--out", str(self.out), "--cache-dir", str(self.cache), *extra]
        code, out = run_cli(*args)
        runs = self.runs()
        summary = json.loads((runs[-1] / "summary.json").read_text(encoding="utf-8"))
        recs = [json.loads(l) for l in (runs[-1] / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        return code, out, summary, recs

    def test_full_flow(self):
        code, out, s, recs = self.run_eval("--trials", "2", "--no-llm", "--baseline", "claude-baseline",
                                           "--tag", "smoke", "--tag", "skills", "--tag", "sample-harness")
        self.assertEqual(code, 0, out)
        P = s["profiles"]
        # 配布物ありはフォーマット・スキル・否定タスクすべて合格
        self.assertEqual(P["claude-ds-lite"]["pass_hat_k"], 1.0, out)
        self.assertEqual(P["codex-ds-lite"]["pass_hat_k"], 1.0, out)
        # ベースラインは形式ルールを知らない / スキルがない → 否定タスクだけ合格
        # ベースラインは計算と抽出（配布物に依らない）だけ合格: 5 タスク中 2
        self.assertAlmostEqual(P["claude-baseline"]["pass_hat_k"], 2 / 5)
        self.assertIn("clarification", P["claude-baseline"]["failure_tags"])  # 曖昧な依頼で確認せずに書いた
        self.assertIn("instruction_violation", P["claude-baseline"]["failure_tags"])
        self.assertIn("skill_selection", P["claude-baseline"]["failure_tags"])
        self.assertEqual(P["codex-ds-lite"]["total_cost_usd"], None)  # Codex は pricing なし → 不明（0 で埋めない）
        self.assertAlmostEqual(P["claude-ds-lite"]["total_cost_usd"], (0.01 * 4 + 0.002) * 2)  # 4 タスク × $0.01 + 計算 $0.002、2 試行
        self.assertEqual(len(recs), 4 * 5 * 2)
        codex_skill = [r for r in recs if r["profile_id"] == "codex-ds-lite" and r["task_id"] == "csv-summary-skill"]
        self.assertEqual(codex_skill[0]["skill_detection"], "heuristic")
        # 隔離: 一時ホーム・設定ディレクトリ・作業ディレクトリが試行ごとに別、親の CLAUDECODE は消える
        logs = [json.loads(l) for l in self.argv_log.read_text().splitlines()]
        self.assertEqual(len({l["cfg"] for l in logs}), len(logs))
        self.assertTrue(all(l["home"] and l["cfg"].startswith(l["home"]) for l in logs))
        self.assertTrue(all(l["claudecode"] is None for l in logs))
        claude_argv = [l["argv"] for l in logs if l["argv"][0] == "-p"]
        codex_argv = [l["argv"] for l in logs if l["argv"][0] == "exec"]
        for flag in ("--output-format", "--verbose", "--max-turns", "--model", "--allowedTools",
                     "--max-budget-usd", "--settings"):
            self.assertIn(flag, claude_argv[0])
        self.assertTrue(all("--include-hook-events" not in a for a in claude_argv))  # hook_used のないタスクでは記録しない
        # Codex は配布物の hooks を実行するため信頼確認を省略する
        self.assertTrue(codex_argv and all("--dangerously-bypass-hook-trust" in a for a in codex_argv))
        run_dir = self.runs()[-1]
        html = (run_dir / "report.html").read_text(encoding="utf-8")
        self.assertIn("基準 <code>claude-baseline</code> との差", html)
        self.assertIn("Δ 開始時の文脈", html)
        prof = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["profiles"]
        self.assertGreater(prof["claude-ds-lite"]["mean_context_tokens"], prof["claude-baseline"]["mean_context_tokens"])
        self.assertNotIn("<script", html)
        # 合格試行の作業ディレクトリと一時ホームは消えている（--keep failed）
        passed = next(r for r in recs if r["passed"])
        self.assertFalse((Path(passed["trial_dir"]) / "workdir").exists())
        self.assertFalse((Path(passed["trial_dir"]) / "home").exists())
        failed = next(r for r in recs if not r["passed"])
        self.assertTrue((Path(failed["trial_dir"]) / "workdir").exists())

        # 2 回目: 何も変えなければ全試行がキャッシュから再利用され、エージェントは呼ばれない
        n_calls = len(logs)
        code, out, s2, recs2 = self.run_eval("--trials", "2", "--no-llm", "--tag", "smoke", "--tag", "skills", "--tag", "sample-harness")
        self.assertEqual(code, 0)
        self.assertTrue(all(r["from_cache"] for r in recs2))
        self.assertEqual(len(self.argv_log.read_text().splitlines()), n_calls)
        self.assertEqual(s2["profiles"]["claude-baseline"]["pass_hat_k"], P["claude-baseline"]["pass_hat_k"])
        runs = self.runs()
        gate_args = ["--margin", "0.1", "--min-tasks", "2"]
        self.assertEqual(run_cli("gate", "--current", str(runs[-1]), "--previous", str(runs[0]), *gate_args)[0], 0)
        code, out = run_cli("gate", "--current", str(runs[-1]), "--previous", str(runs[0]), "--margin", "0.1")
        self.assertEqual(code, 3, out)  # 5 タスクでは既定の最低 10 タスクに届かない → 判定不能
        with self.assertRaises(SystemExit):  # マージンは毎回明示する（結果を見てから決めない）
            run_cli("gate", "--current", str(runs[-1]), "--previous", str(runs[0]))

        # 配布物を変えると、そのプロファイルの試行だけ再実行される
        claude_md = self.ex / "harnesses" / "ds-lite" / "CLAUDE.md"
        claude_md.write_text("# 形式ルールを削除した版\n", encoding="utf-8")
        code, out, s3, recs3 = self.run_eval("--trials", "2", "--no-llm", "--tag", "smoke", "--tag", "skills", "--tag", "sample-harness")
        rerun = {r["profile_id"] for r in recs3 if not r["from_cache"]}
        self.assertEqual(rerun, {"claude-ds-lite", "codex-ds-lite"})
        self.assertLess(s3["profiles"]["claude-ds-lite"]["pass_hat_k"], 1.0)
        code, out = run_cli("gate", "--current", str(self.runs()[-1]), "--previous", str(runs[0]), *gate_args)
        self.assertIn(code, (1, 3), out)  # 5 タスクでは悪化が区間で言い切れるとは限らない。通過はしない
        self.assertIn("claude-ds-lite/csv-summary-format", out)  # 下がったタスクは診断として出る

    def test_llm_judge_only_when_code_passes(self):
        args = ["--trials", "1", "--task", "csv-summary-insight", "--judge-agent", "claude_code", "--judge-executable", sys.executable, str(FAKE / "fake_claude.py")]
        code, out, s, recs = self.run_eval(*args)
        self.assertEqual(code, 0, out)
        by = {r["profile_id"]: r for r in recs}
        llm = lambda r: [g for g in r["grader_results"] if g["type"] == "llm"][0]
        # 偽 claude は「考察」を頼まれると店舗名入りの考察を書く → コード判定合格 → 判定を実行して PASS
        self.assertEqual(llm(by["claude-ds-lite"])["status"], "pass", by["claude-ds-lite"]["grader_results"])
        self.assertEqual(by["claude-ds-lite"]["judge_cost_usd"], 0.001)
        self.assertTrue(by["claude-ds-lite"]["passed"])
        # 偽 codex は考察を書かないが数値は正しい → 判定を実行して FAIL
        self.assertEqual(llm(by["codex-ds-lite"])["status"], "fail")
        # --no-llm なら not_run（分母から除外）
        code, out, s, recs = self.run_eval("--trials", "1", "--task", "csv-summary-insight", "--no-llm")
        self.assertTrue(all(llm(r)["status"] == "not_run" for r in recs))

    def test_rate_limit_retry_timeout_and_budget(self):
        t = self.ex / "tasks"
        (t / "rl.yaml").write_text("id: rl\ntargets: [claude_code]\nprompt: FAKE_RATELIMIT\nallow_tools: [Read]\n"
                                   "graders: [{type: regex, pattern: ok}, {type: tool_used, tool: Bash, max: 0}]\n", encoding="utf-8")
        (t / "to.yaml").write_text("id: to\ntargets: [claude_code]\nprompt: FAKE_TIMEOUT\nlimits: {timeout_s: 2}\nallow_tools: [Read]\n"
                                   "graders: [{type: regex, pattern: ok}, {type: tool_used, tool: Bash, max: 0}]\n", encoding="utf-8")
        code, out = run_cli("run", "--tasks", str(t / "rl.yaml"), str(t / "to.yaml"), "--profiles", str(self.ex / "profiles" / "claude-baseline.yaml"),
                            "--out", str(self.out), "--cache-dir", str(self.cache), "--no-llm", "--retry-infra", "1", "--retry-wait-s", "0")
        self.assertEqual(code, 0, out)
        recs = {json.loads(l)["task_id"]: json.loads(l) for l in (self.runs()[-1] / "trials.jsonl").read_text().splitlines()}
        self.assertTrue(recs["rl"]["passed"], recs["rl"])  # 429 → 再試行で成功
        self.assertIn("再試行 1/1", out)
        self.assertEqual(recs["to"]["error"]["type"], "timeout")
        self.assertTrue(recs["to"]["valid"])  # タイムアウトは失敗として数える（除外しない）
        self.assertFalse(recs["to"]["passed"])

        # 予算上限: 0 ドルなら新規試行は実行されない。履歴のない呼び出しはタスクの上限（既定の見積もり）で数えるので、
        # 開始前の門が先に止める（何も実行しない）
        runs_before = len(self.runs())
        code, out = run_cli("run", "--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles",
                            str(self.ex / "profiles" / "claude-baseline.yaml"), "--out", str(self.out),
                            "--no-cache", "--max-cost-usd", "0", "--no-llm")
        self.assertEqual(code, 2, out)
        self.assertIn("止めました", out)
        self.assertEqual(len(self.runs()), runs_before)
        # 門を通した（見積もりを 0 にした）あとの、実行中の上限: 新規試行は実行されず budget_stop（集計からも除外）
        with mock.patch.object(Runner, "estimated_total", return_value=0.0):
            code, out = run_cli("run", "--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles",
                                str(self.ex / "profiles" / "claude-baseline.yaml"), "--out", str(self.out),
                                "--no-cache", "--max-cost-usd", "0", "--no-llm")
        last = self.runs()[-1]
        rec = json.loads((last / "trials.jsonl").read_text().splitlines()[0])
        self.assertEqual(rec["error"]["type"], "budget_stop")
        self.assertEqual(json.loads((last / "summary.json").read_text())["meta"]["not_run"], 1)

    def test_relative_out_dir(self):
        """--out を相対パスで指定しても（既定の results）、一時ホームと配布物が正しく渡る。"""
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            code, out = run_cli("run", "--tasks", str(self.ex / "tasks" / "csv-summary-format.yaml"),
                                "--task", "csv-summary-format", "--profiles",
                                str(self.ex / "profiles" / "claude-ds-lite.yaml"), "--no-llm", "--out", "results",
                                "--cache-dir", "cache")
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, out)
        run = sorted(d for d in (self.tmp / "results").iterdir() if d.is_dir())[-1]
        rec = json.loads((run / "trials.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertTrue(rec["passed"], rec["grader_results"])
        self.assertTrue(Path(json.loads(self.argv_log.read_text().splitlines()[0])["cfg"]).is_absolute())

    def test_judge_uses_profile_env_and_failure_is_excluded(self):
        prof = self.ex / "profiles" / "claude-ds-lite.yaml"
        prof.write_text(prof.read_text(encoding="utf-8") + "\nenv: {FAKE_MARKER: from-profile}\nextra_args: [--add-dir, '{workdir}']\n",
                        encoding="utf-8")
        args = ["--trials", "1", "--task", "csv-summary-insight", "--judge-agent", "claude_code", "--judge-executable", sys.executable, str(FAKE / "fake_claude.py"),
                "--judge-profile", "claude-ds-lite"]
        code, out, s, recs = self.run_eval(*args)
        self.assertEqual(code, 0, out)
        logs = [json.loads(l) for l in self.argv_log.read_text().splitlines()]
        judge_logs = [l for l in logs if "json" in l["argv"]]
        self.assertTrue(judge_logs and all(l["marker"] == "from-profile" for l in judge_logs))
        # extra_args の {workdir} は試行ごとの作業ディレクトリに置換される
        trial = next(l for l in logs if "stream-json" in l["argv"] and l["marker"] == "from-profile")
        self.assertEqual(Path(trial["argv"][trial["argv"].index("--add-dir") + 1]), Path(trial["cwd"]))
        # 判定が認証エラー → その試行は除外（失敗に数えない）、キャッシュもしない
        os.environ["FAKE_JUDGE_FAIL"] = "1"
        code, out, s, recs = self.run_eval(*args, "--no-cache")
        r = next(r for r in recs if r["profile_id"] == "claude-ds-lite")
        self.assertEqual(r["error"]["type"], "judge_error", r)
        self.assertFalse(r["valid"])
        self.assertEqual(s["profiles"]["claude-ds-lite"]["excluded_reasons"], {"judge_error": 1})

    def test_llm_only_task_without_llm_is_not_graded(self):
        t = self.ex / "tasks" / "llm-only.yaml"
        t.write_text("id: llm-only\ntargets: [claude_code]\nprompt: 17 × 23 は？\nallow_tools: [Read]\n"
                     "graders: [{type: llm, criteria: 391 と答えている}]\n", encoding="utf-8")
        code, out = run_cli("run", "--tasks", str(t), "--profiles", str(self.ex / "profiles" / "claude-baseline.yaml"),
                            "--out", str(self.out), "--cache-dir", str(self.cache), "--no-llm")
        rec = json.loads((self.runs()[-1] / "trials.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["error"]["type"], "not_graded")
        self.assertFalse(rec["valid"])

    # SIGINT の扱いを指定してから python を exec し直す小さなラッパー（preexec_fn は親にスレッドがあると止まりうるので使わない）。
    # 使い方: python -c SIGINT_WRAPPER SIG_DFL|SIG_IGN <python の引数...>。入れ子にすれば「無視した親から起動」も作れる
    SIGINT_WRAPPER = ("import os, signal, sys; signal.signal(signal.SIGINT, getattr(signal, sys.argv[1])); "
                      "os.execv(sys.executable, [sys.executable, *sys.argv[2:]])")

    def _ctrl_c_run(self, launch: list[str]) -> None:
        """Ctrl-C で未開始の試行は始めず、実行中のエージェントは止め、一時ホームを残さない。launch は harness_eval の前に付ける起動のしかた。"""
        t = self.ex / "tasks" / "slow.yaml"
        t.write_text("id: slow\ntargets: [claude_code]\nprompt: FAKE_TIMEOUT\nlimits: {timeout_s: 120}\nallow_tools: [Read]\n"
                     "graders: [{type: regex, pattern: ok}, {type: tool_used, tool: Bash, max: 0}]\n", encoding="utf-8")
        # 偽 CLI の sleep は、止めずに自然に終わると下の 15 秒の条件を満たせない長さ（止めたことを確かめられる）で、かつ失敗時に
        # 待つ 30 秒より短くする（別セッションの偽 CLI がテストのあとまで残らない）
        os.environ["FAKE_TIMEOUT_SECONDS"] = "20"
        self.addCleanup(os.environ.pop, "FAKE_TIMEOUT_SECONDS", None)
        cmd = [*launch, "-m", "harness_eval", "run", "--tasks", str(t), "--profiles",
               str(self.ex / "profiles" / "claude-baseline.yaml"), "--trials", "3", "--no-llm",
               "--out", str(self.out), "--cache-dir", str(self.cache)]
        # ハーネスは別セッションで起動する（失敗時にハーネスとその子をプロセスグループごと止められるように。SIGINT は pid に送る）
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        with reap_on_failure(proc, self.argv_log):  # 検証（アサーション）の失敗でも、ハーネスと偽 CLI を置き土産にしない
            deadline = time.monotonic() + 20
            while not (self.argv_log.exists() and self.argv_log.read_text().strip()) and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(0.5)
            fake_pid = json.loads(self.argv_log.read_text().splitlines()[0])["pid"]  # 偽 CLI（別セッションのリーダー）
            t0 = time.monotonic()
            proc.send_signal(signal.SIGINT)
            out, _ = proc.communicate(timeout=30)
            self.assertLess(time.monotonic() - t0, 15, out)
            self.assertEqual(proc.returncode, 130, out)
            self.assertEqual(len(self.argv_log.read_text().splitlines()), 1, out)  # 2・3 試行目は始まらない
            self.assertEqual(list(self.out.rglob("home")), [])
            self.assertEqual(list(self.cache.glob("*.json")) if self.cache.exists() else [], [])  # 中断した試行はキャッシュしない
            deadline = time.monotonic() + 5  # 実行中だった偽 CLI も止まっている（親が抜けたあと init が回収するまで少し待つ）
            while _alive(fake_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(_alive(fake_pid), f"偽 CLI（pid {fake_pid}）が残っている\n{out}")

    @unittest.skipIf(os.name == "nt", "SIGINT の送り方が異なるため POSIX のみ")
    def test_ctrl_c_stops_quickly_and_cleans_up(self):
        # バックグラウンド起動（bgjob・nohup など）では呼び出し元が SIGINT を無視しており、子もそれを引き継ぐ。
        # 端末からの Ctrl-C と同じ条件にするため、ラッパーで SIGINT を既定の動作に戻してから起動する
        self._ctrl_c_run([sys.executable, "-c", self.SIGINT_WRAPPER, "SIG_DFL"])

    @unittest.skipIf(os.name == "nt", "SIGINT の送り方が異なるため POSIX のみ")
    def test_ctrl_c_from_sigint_ignoring_parent(self):
        """SIGINT を無視した親（バックグラウンド起動）から起動しても、既定に戻すラッパーを通せば同じく止まる。"""
        self._ctrl_c_run([sys.executable, "-c", self.SIGINT_WRAPPER, "SIG_IGN",
                          "-c", self.SIGINT_WRAPPER, "SIG_DFL"])

    def test_hook_used_end_to_end(self):
        (self.ex / "harnesses" / "hooked").mkdir()
        (self.ex / "harnesses" / "hooked" / "settings.json").write_text(
            '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}', encoding="utf-8")
        for name, agent in (("claude-hooked", "claude_code"), ("codex-hooked", "codex")):
            fake = FAKE / ("fake_claude.py" if agent == "claude_code" else "fake_codex.py")
            (self.ex / "profiles" / f"{name}.yaml").write_text(
                f"id: {name}\nagent: {agent}\ninstall: [{{copy: ../harnesses/hooked/settings.json, to: '{{config_dir}}/settings.json'}}]\n"
                f"executable: [{json.dumps(sys.executable)}, {json.dumps(str(fake))}]\n" + SUFFIX, encoding="utf-8")
        t = self.ex / "tasks" / "hook.yaml"
        t.write_text("id: hook\ntargets: [claude_code, codex]\nprompt: 17 × 23 は？\nallow_tools: [Read]\n"
                     "graders: [{type: regex, pattern: '391'}, {type: hook_used, hook: 'SessionStart:.*', outcome: success}]\n",
                     encoding="utf-8")
        code, out = run_cli("run", "--tasks", str(t), "--profiles", str(self.ex / "profiles" / "claude-hooked.yaml"),
                            str(self.ex / "profiles" / "codex-hooked.yaml"), str(self.ex / "profiles" / "claude-baseline.yaml"),
                            "--out", str(self.out), "--cache-dir", str(self.cache), "--no-llm")
        self.assertEqual(code, 0, out)
        recs = {json.loads(l)["profile_id"]: json.loads(l) for l in
                (self.runs()[-1] / "trials.jsonl").read_text(encoding="utf-8").splitlines()}
        status = lambda p: [g["status"] for g in recs[p]["grader_results"]]
        self.assertEqual(status("claude-hooked"), ["pass", "pass"])
        self.assertEqual(status("claude-baseline"), ["pass", "fail"])  # 配布物なし → hook は動かない
        self.assertEqual(status("codex-hooked"), ["pass", "not_run"])   # Codex は記録がないので判定しない
        self.assertTrue(recs["codex-hooked"]["passed"])
        self.assertEqual(recs["codex-hooked"]["warnings"], [])  # 信頼確認省略の既知の通知は警告にしない

    def test_monthly_budget(self):
        """--monthly-budget-usd: 今月の実績（キャッシュ再利用分を除く）を引いた残りが上限になる。"""
        args = ["--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles", str(self.ex / "profiles" / "claude-baseline.yaml"),
                "--out", str(self.out), "--cache-dir", str(self.cache), "--no-llm"]
        self.assertEqual(run_cli("run", *args)[0], 0)  # 偽 claude はこのタスクで $0.002
        code, out = run_cli("plan", *args, "--no-cache", "--monthly-budget-usd", "1")
        self.assertIn("今月の実績（claude_code）: $0.0020", out)
        led = self.out / "spend.jsonl"
        ledger = [json.loads(l) for l in led.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(x["usd"], x["agent"], x["billing"]) for x in ledger], [(0.002, "claude_code", "api")])  # 発生のたびに台帳へ
        # Codex の口座の支出は Claude の予算を減らさない（別々の月額上限）
        with led.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": ledger[0]["at"], "usd": 5.0, "run_id": "x", "agent": "codex", "billing": "api"}) + "\n")
        self.assertIn("今月の実績（claude_code）: $0.0020", run_cli("plan", *args, "--no-cache", "--monthly-budget-usd", "1")[1])
        code, out = run_cli("run", *args, "--no-cache", "--monthly-budget-usd", "0.002")
        rec = json.loads((self.runs()[-1] / "trials.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["error"]["type"], "budget_stop")
        # サブスクリプションは呼び出しごとの請求がないので月の予算では止めない（API 換算の推定額は台帳に残す）
        prof = self.ex / "profiles" / "claude-baseline.yaml"
        prof.write_text(prof.read_text(encoding="utf-8") + "billing: subscription\n", encoding="utf-8")
        code, out = run_cli("run", *args, "--no-cache", "--monthly-budget-usd", "0.002")
        rec = json.loads((self.runs()[-1] / "trials.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertTrue(rec["passed"], rec["error"])
        self.assertEqual(json.loads(led.read_text(encoding="utf-8").splitlines()[-1])["billing"], "subscription")

    def test_doctor_reports_inherited_route_variables(self):
        """環境変数は許可リスト: 親の環境にある経路の変数（API キーなど）も、宣言しなければ試行に渡さない。doctor は名前だけ出す。"""
        from harness_eval.isolation import ROUTE_VARS
        clean = {k: v for k, v in os.environ.items() if k not in {x for xs in ROUTE_VARS.values() for x in xs}}
        with mock.patch.dict(os.environ, {**clean, "CLAUDE_CODE_CLIENT_CERT": "/c.pem"}, clear=True):
            code, out = run_cli("doctor", "--profiles", str(self.ex / "profiles"), "--out", str(self.out))
            self.assertEqual(code, 0, out)  # 渡さない変数は注意として名前を出すだけ（NG にしない）
            self.assertIn("CLAUDE_CODE_CLIENT_CERT", out)
            self.assertIn("試行に渡しません", out)
            os.environ["ANTHROPIC_API_KEY"] = "sk-secret-value"
            code, out = run_cli("doctor", "--profiles", str(self.ex / "profiles"), "--out", str(self.out))
        self.assertEqual(code, 0, out)  # 黙って引き継ぐことはもうないので NG ではない（宣言しなければ渡らない、と知らせる）
        self.assertIn("ANTHROPIC_API_KEY", out)
        self.assertIn("宣言されていないので試行に渡しません", out)
        self.assertIn("inherit_env", out)  # 直し方は「名前を宣言」（値をプロファイルに書かせない）
        self.assertNotIn("sk-secret-value", out)
        # 親の値を使うと名前だけで宣言すれば OK（値はプロファイルにもログにも出ない）
        prof = self.ex / "profiles" / "claude-baseline.yaml"
        prof.write_text(prof.read_text(encoding="utf-8") + "inherit_env: [ANTHROPIC_API_KEY]\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {**clean, "ANTHROPIC_API_KEY": "sk-secret-value"}, clear=True):
            code, out = run_cli("doctor", "--profiles", str(prof), "--out", str(self.out))
        self.assertEqual(code, 0, out)
        self.assertNotIn("sk-secret-value", out + prof.read_text(encoding="utf-8"))
        # 宣言したのに親の環境にない → doctor は NG、run は警告（全試行がログインできずに終わるのを防ぐ）
        with mock.patch.dict(os.environ, clean, clear=True):
            code, out = run_cli("doctor", "--profiles", str(prof), "--out", str(self.out))
            self.assertEqual(code, 1, out)
            self.assertIn("ANTHROPIC_API_KEY", out)
            self.assertIn("設定されていません", out)
            code, out = run_cli("run", "--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles", str(prof),
                                "--out", str(self.out), "--cache-dir", str(self.cache), "--no-llm")
            self.assertIn("設定されていません", out)
        # 親の環境にだけ ANTHROPIC_BASE_URL がある: 試行に渡らないのでゲートウェイの別名の注意は出さない（渡さない旨は別に出る）
        env_gw = {**clean, "ANTHROPIC_API_KEY": "sk-secret-value", "ANTHROPIC_BASE_URL": "https://gateway.example"}
        with mock.patch.dict(os.environ, env_gw, clear=True):
            code, out = run_cli("doctor", "--profiles", str(prof), "--out", str(self.out))
        self.assertEqual(code, 0, out)
        self.assertNotIn("ANTHROPIC_DEFAULT_OPUS_MODEL", out)
        # inherit_env でゲートウェイを渡すのに ANTHROPIC_DEFAULT_*_MODEL が無ければ doctor が注意を出す（終了コードは 0）
        gw = self.tmp / "claude-gateway.yaml"
        fake = FAKE / "fake_claude.py"
        inherit = ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", *FAKE_VARS]
        gw.write_text(
            "id: claude-gateway\nagent: claude_code\nmodel: sonnet\n"
            f"inherit_env: [{', '.join(inherit)}]\n"
            f"executable: [{json.dumps(sys.executable)}, {json.dumps(str(fake))}]\n"
            "sandbox: off\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, env_gw, clear=True):
            code, out = run_cli("doctor", "--profiles", str(gw), "--out", str(self.out))
        self.assertEqual(code, 0, out)
        self.assertIn("注意:", out)
        self.assertIn("ANTHROPIC_DEFAULT_OPUS_MODEL", out)
        self.assertIn("不利", out)

    def test_refuses_out_under_instruction_files(self):
        """--out より上に CLAUDE.md などがあると、基準（配布物なし）にも読み込まれるため run は止まる。明示すれば実行し記録する。"""
        outer = self.tmp / "outer"
        (outer / ".claude" / "skills" / "leak").mkdir(parents=True)
        (outer / "CLAUDE.md").write_text("rule", encoding="utf-8")
        args = ["--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles", str(self.ex / "profiles" / "claude-baseline.yaml"),
                "--out", str(outer / "results"), "--cache-dir", str(self.cache), "--no-llm"]
        code, out = run_cli("run", *args)
        self.assertEqual(code, 2, out)
        self.assertIn("CLAUDE.md", out)
        self.assertFalse((outer / "results").exists())
        code, out = run_cli("doctor", "--profiles", str(self.ex / "profiles" / "claude-baseline.yaml"), "--out", str(outer / "results"))
        self.assertEqual(code, 1, out)
        self.assertIn("CLAUDE.md", out)
        code, out = run_cli("run", *args, "--allow-ancestor-instructions")
        self.assertEqual(code, 0, out)
        run_dir = sorted(d for d in (outer / "results").iterdir() if d.is_dir())[-1]
        meta = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["meta"]
        self.assertTrue(any(p.endswith("CLAUDE.md") for p in meta["ancestor_instructions"]))
        self.assertIn("CLAUDE.md", (run_dir / "report.html").read_text(encoding="utf-8"))

    def test_gate_missing_summary(self):
        code, out = run_cli("gate", "--current", str(self.tmp / "nope"), "--previous", str(self.tmp / "nope2"), "--margin", "0.05")
        self.assertEqual(code, 2, out)
        self.assertIn("summary.json", out)

    def test_judge_account_budget(self):
        """Codex の試行でも、LLM 判定が Claude の口座を使うなら Claude の月の予算で止める。"""
        led = self.out / "spend.jsonl"
        led.parent.mkdir(parents=True)
        led.write_text(json.dumps({"at": datetime.now().astimezone().isoformat(), "usd": 5.0, "run_id": "x",
                                   "agent": "claude_code", "billing": "api"}) + "\n", encoding="utf-8")
        args = ["run", "--tasks", str(self.ex / "tasks" / "csv-summary-insight.yaml"), "--profiles",
                str(self.ex / "profiles" / "codex-baseline.yaml"), str(self.ex / "profiles" / "claude-baseline.yaml"),
                "--out", str(self.out), "--cache-dir", str(self.cache), "--no-cache", "--monthly-budget-usd", "1",
                "--judge-profile", "claude-baseline"]
        code, out = run_cli(*args)
        recs = [json.loads(l) for l in (self.runs()[-1] / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual({r["profile_id"]: (r["error"] or {}).get("type") for r in recs},
                         {"codex-baseline": "budget_stop", "claude-baseline": "budget_stop"}, out)

    def test_interrupted_before_retry_does_not_call_agent(self):
        """再試行待ちの間に Ctrl-C された試行は、新しくエージェントを呼ばずに interrupted で終わる。"""
        from harness_eval.runner import RunOptions, Runner
        from harness_eval.spec import load_profiles, load_tasks
        r = Runner(load_tasks([str(self.ex / "tasks" / "arithmetic-no-skill.yaml")]),
                   load_profiles([str(self.ex / "profiles" / "claude-baseline.yaml")]),
                   RunOptions(llm=False, use_cache=False, log=lambda s: None), self.out)
        r.interrupted.set()
        t, p = r.pairs[0]
        rec = r._one(t, p, 0, lambda x: None)
        self.assertEqual(rec.error["type"], "interrupted")
        self.assertFalse(self.argv_log.exists())

    def test_harvest(self):
        """履歴 → 架空化した下書き。元の依頼文は書き出し先に残らず、元の識別子が残った案は作り直す。"""
        hist = self.tmp / "hist" / ".claude"
        secret = "営業部の依頼: acme_orders_2026 から先月分の注文合計を出してほしい"
        rows = [{"display": secret, "pastedContents": {}, "timestamp": 1792671000000, "sessionId": "s1"},
                {"display": "雑談です。今日は天気がいいですね、そう思いませんか", "pastedContents": {}, "timestamp": 1792671100000, "sessionId": "s2"},
                {"display": "倉庫ごとの在庫数を集計して一覧にしてください（2026年版）", "pastedContents": {}, "timestamp": 1792671200000, "sessionId": "s3"}]
        hist.mkdir(parents=True)
        (hist / "history.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        out = self.tmp / "harvested"
        exe = ["--executable", sys.executable, str(FAKE / "fake_claude.py")]
        code, log = run_cli("harvest", "--out", str(out), "--source", str(hist), "--dry-run", *exe)
        self.assertEqual(code, 0, log)
        self.assertIn("候補 3 件", log)
        self.assertFalse(out.exists())  # dry-run は何も書かない
        ledger = self.tmp / "results" / "spend.jsonl"
        cwd = os.getcwd()
        os.chdir(self.tmp)  # README の例と同じ相対パスの --out（採点スクリプトは別の cwd で動くので、解決しないと全件落ちる）
        try:
            code, log = run_cli("harvest", "--out", "harvested", "--source", str(hist), "--ledger", str(ledger), *exe)
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, log)
        self.assertNotIn(secret, log)  # 依頼の本文は表示しない
        written = sorted(p.name for p in (out / "tasks").glob("*.yaml"))
        self.assertEqual(written, ["h-monthly-orders-2.yaml", "h-monthly-orders.yaml"], log)
        self.assertIn("評価に向かない依頼 1 件", log)
        everything = "".join(f.read_text(encoding="utf-8", errors="replace") for f in out.rglob("*") if f.is_file())
        self.assertNotIn("acme_orders_2026", everything)  # 元の識別子が残った案は作り直された
        self.assertNotIn("営業部の依頼", everything)
        self.assertEqual(len(ledger.read_text().splitlines()), 4)  # 書き換え 4 回分（うち 1 回は作り直し）の費用
        code, log = run_cli("validate", "--tasks", str(out / "tasks"), "--profiles", str(self.ex / "profiles"))
        self.assertEqual(code, 0, log)
        self.assertNotIn("過程を見るグレーダー", log)  # 「本物の環境に接続しようとしていない」を必ず付ける
        # 人が確認したあと: 採点スクリプトを実行して、正解例で通り何もしなければ落ちることを確かめる
        code, log = run_cli("validate", "--tasks", str(out / "tasks"), "--profiles", str(self.ex / "profiles"), "--selftest")
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count(": OK"), 2, log)
        # 未ログインなら最初の 1 件で止める（全件で失敗し続けない）
        os.environ["FAKE_JUDGE_FAIL"] = "1"
        code, log = run_cli("harvest", "--out", str(self.tmp / "noauth"), "--source", str(hist), "--ledger", str(ledger), *exe)
        os.environ.pop("FAKE_JUDGE_FAIL")
        self.assertIn("中止: 認証エラー", log)
        self.assertEqual(log.count("中止"), 1)
        # 履歴がなければ同梱の標準タスクを書き出す
        empty = self.tmp / "empty"
        empty.mkdir()
        code, log = run_cli("harvest", "--out", str(self.tmp / "fallback"), "--source", str(empty), *exe)
        self.assertIn("同梱の標準タスク", log)
        code, log = run_cli("validate", "--tasks", str(self.tmp / "fallback" / "tasks"), "--profiles", str(self.ex / "profiles"),
                            "--selftest")
        self.assertEqual(code, 0, log)
        self.assertIn("タスク 6 件", log)
        self.assertEqual(log.count(": OK"), 4, log)  # 正解例も一緒に書き出され、書き出し先でも採点を確かめられる

    def test_plan_and_validate(self):
        code, out = run_cli("validate", "--tasks", str(self.ex / "tasks"), "--profiles", str(self.ex / "profiles"))
        self.assertEqual(code, 0)
        # 既定では sample-harness の 2 タスクを除外する（4 タスク × 4 プロファイル = 16）
        code, out = run_cli("plan", "--tasks", str(self.ex / "tasks"), "--profiles", str(self.ex / "profiles"),
                            "--trials", "3", "--cache-dir", str(self.cache))
        self.assertEqual(code, 0)
        self.assertIn("組み合わせ 16 × 試行 3 = 48 試行", out)
        self.assertIn("CLI 9.9.9", out)
        # --include-sample-harness で全 6 タスク（6 × 4 = 24）
        code, out = run_cli("plan", "--tasks", str(self.ex / "tasks"), "--profiles", str(self.ex / "profiles"),
                            "--trials", "3", "--cache-dir", str(self.cache), "--include-sample-harness")
        self.assertEqual(code, 0)
        self.assertIn("組み合わせ 24 × 試行 3 = 72 試行", out)

    def test_holdout_run_ledger_and_promote(self):
        """holdout は単独で実行し、台帳に id とハッシュだけを残す。promote は台帳から評価済みの候補の数を数える。"""
        tasks = self.ex / "tasks"
        for name in ("csv-summary-format", "arithmetic-no-skill"):
            f = tasks / f"{name}.yaml"
            f.write_text(f.read_text(encoding="utf-8") + "\nsplit: holdout\n", encoding="utf-8")
        profiles = [str(self.ex / "profiles" / f"{p}.yaml") for p in ("claude-baseline", "claude-ds-lite")]
        common = ["--tasks", str(tasks), "--profiles", *profiles, "--out", str(self.out), "--cache-dir", str(self.cache),
                  "--no-llm", "--include-sample-harness"]
        code, out = run_cli("run", *common)
        self.assertEqual(code, 2, out)  # holdout と他のタスクを混ぜた実行は止める
        self.assertIn("holdout", out)
        code, out = run_cli("run", *common, "--split", "holdout", "--trials", "2")
        self.assertEqual(code, 0, out)
        run_dir = self.runs()[-1]
        rows = [json.loads(l) for l in (self.out / "holdout_uses.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(sorted(rows[0]["tasks"]), ["arithmetic-no-skill", "csv-summary-format"])
        self.assertEqual(set(rows[0]["profiles"]), {"claude-baseline", "claude-ds-lite"})
        self.assertFalse(self.cache.exists() and any(self.cache.iterdir()))  # holdout の試行はキャッシュに残さない
        ledger_text = (self.out / "holdout_uses.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("sales.csv", ledger_text)  # プロンプトの中身は書かない
        meta = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["meta"]
        self.assertEqual(meta["tasks"]["csv-summary-format"]["split"], "holdout")
        self.assertTrue(meta["profiles"]["claude-baseline"]["install_empty"])
        code, out = run_cli("promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                            "--max-regressions", "0", "--min-tasks", "2")
        self.assertEqual(code, 3, out)  # 2 タスクでは符号検定が有意にならない → 判定不能
        r = json.loads((run_dir / "promote.json").read_text(encoding="utf-8"))
        self.assertEqual((r["comparisons"], r["regressed"]), (1, []))  # 基準（配布物なし）は候補に数えない → ds-lite の 1
        self.assertIn("雑音幅", out)
        self.assertIn("開始時の文脈", out)  # 成功率での判定でも固定費・費用の差を出す
        self.assertIn("合格 1 件あたりの費用の差", out)
        # 同じ実行を別の目的でも判定すると、通る方を選べてしまう → 台帳に目的を残し、2 つ目の目的は候補 1 つ分として数える
        code, out = run_cli("promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                            "--max-regressions", "0", "--min-tasks", "2", "--objective", "efficiency")
        self.assertEqual(code, 2, out)  # 効率の判定には許容幅（--margin）が要る
        code, out = run_cli("promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                            "--max-regressions", "0", "--min-tasks", "2", "--objective", "efficiency", "--margin", "0.05")
        self.assertIn(code, (1, 3), out)
        self.assertIn("別の目的", out)
        r = json.loads((run_dir / "promote.json").read_text(encoding="utf-8"))
        self.assertEqual((r["objective"], r["comparisons"]), ("efficiency", 2))
        promotes = [json.loads(l)["promote"] for l in (self.out / "holdout_uses.jsonl").read_text(encoding="utf-8").splitlines()
                    if "promote" in json.loads(l)]
        self.assertEqual([p["objective"] for p in promotes], ["success", "efficiency"])
        # 台帳に書けなくても判定は返す（注意を出す）。台帳にこの実行の記録（判定の行ではなく実行の行）がなければ知らせる
        bad = self.out / "ledger-dir"
        bad.mkdir()
        code, out = run_cli("promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                            "--max-regressions", "0", "--min-tasks", "2", "--holdout-log", str(bad))
        self.assertEqual(code, 3, out)
        self.assertIn("記録できません", out)
        locked = self.out / "locked.jsonl"
        if os.name == "nt":  # Windows では chmod で読めなくできないので、UTF-8 として読めない中身で「読めない台帳」を作る（同じ経路で止まる）
            locked.write_bytes(b"\xff\xfe\x00{}\n")
        else:
            locked.write_text("{}\n", encoding="utf-8")
            locked.chmod(0)
            self.addCleanup(locked.chmod, 0o644)
        common_p = ["promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                    "--max-regressions", "0", "--min-tasks", "2", "--holdout-log", str(locked)]
        self.assertEqual(run_cli(*common_p)[0], 2)  # 評価済みの候補の数を台帳から数えるのに読めない → 止める
        code, out = run_cli(*common_p, "--comparisons", "1")
        self.assertEqual(code, 3, out)  # 数を指定していれば、注意を出して続ける
        self.assertIn("--comparisons を指定しているので続けます", out)
        only_promote = self.out / "only-promote.jsonl"
        only_promote.write_text(json.dumps({"run_id": json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["meta"]["run_id"],
                                            "promote": {"objective": "success"}}) + "\n", encoding="utf-8")
        code, out = run_cli("promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                            "--max-regressions", "0", "--min-tasks", "2", "--holdout-log", str(only_promote))
        self.assertIn("台帳", out)
        self.assertIn("ありません", out)
        code, out = run_cli("run", *common, "--split", "holdout", "--trials", "2")  # もう一度見る → キャッシュを使わず実行し直す
        self.assertEqual(code, 0, out)
        self.assertNotIn("CACHE", out)
        self.assertEqual(len([l for l in (self.out / "holdout_uses.jsonl").read_text(encoding="utf-8").splitlines()
                              if "promote" not in json.loads(l)]), 2)
        code, out = run_cli("promote", "--run", str(run_dir), "--candidate", "claude-ds-lite", "--incumbent", "claude-baseline",
                            "--max-regressions", "0", "--min-improvement", "-0.1")
        self.assertEqual(code, 2, out)  # 負の --min-improvement は条件を緩めるので受け付けない
        code, out = run_cli("gate", "--current", str(run_dir), "--previous", str(run_dir), "--margin", "0.05",
                            "--min-tasks", "2", "--max-regressions", "0")
        self.assertIn("改善 0・悪化 0", out)

    def test_dev_gate_same_id_new_harness(self):
        """図解ガイド 11 章の手順 4: 候補の配布物を現行と同じ id のプロファイルにして dev を実行し、gate で前回（現行）と比べる。"""
        tasks = self.ex / "tasks"
        for name in ("csv-summary-format", "arithmetic-no-skill"):
            f = tasks / f"{name}.yaml"
            f.write_text(f.read_text(encoding="utf-8") + "\nsplit: dev\n", encoding="utf-8")
        prof = self.ex / "profiles"
        nxt = prof / "next" / "claude-baseline-next.yaml"  # 配布物は ds-lite、id は現行（claude-baseline）と同じ
        nxt.parent.mkdir()
        nxt.write_text((prof / "claude-ds-lite.yaml").read_text(encoding="utf-8").replace("id: claude-ds-lite", "id: claude-baseline")
                       .replace("../harnesses/", "../../harnesses/"), encoding="utf-8")
        common = ["--tasks", str(tasks), "--split", "dev", "--include-sample-harness", "--out", str(self.out),
                  "--cache-dir", str(self.cache), "--no-llm"]
        self.assertEqual(run_cli("run", *common, "--profiles", str(prof / "claude-baseline.yaml"))[0], 0)
        self.assertEqual(run_cli("run", *common, "--profiles", str(nxt))[0], 0)
        prev, cur = self.runs()[-2:]
        code, out = run_cli("gate", "--current", str(cur), "--previous", str(prev), "--margin", "0.05", "--min-tasks", "2",
                            "--max-regressions", "0")
        self.assertIn(code, (0, 3), out)  # 比べられる（定義の違いで止まらない）。悪化がないので不通過にならない
        self.assertIn("悪化 0", out)
        self.assertNotIn("止める理由", out)


if __name__ == "__main__":
    unittest.main()
