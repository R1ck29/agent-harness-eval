"""試行の後始末の経路（cleanup.run_steps）の網羅テスト。

後始末の段階（報告ファイルの stat・open・fstat・read・close、報告先のフォルダと試行ルートのハンドルの close、release_home、
費用の確定 _spend、--keep none の作業フォルダ・生ログの削除 _cleanup、キャッシュ、試行の記録 sink）のどれが、どの組み合わせで
失敗しても（EIO・EMFILE・ENOSPC・Ctrl-C）、ほかの段階はすべて実行される:
- FD の数は試行の前に戻り、一時ホーム（複製した認証ファイル）は消え、費用は実行内の合計と台帳に入り、試行は記録される
- 報告の経路の失敗は io_error として記録し、キャッシュに保存しない。ほかの段階の失敗は、すべてを実行したあとに出す
- 試行が例外で終わったときは、その例外を出す（後始末の失敗で置き換えない）
- 再試行は、その試行の後始末がすべて成功したときだけ行う（失敗・中断を捨てて次の solver を起動しない。Issue #25）
- 後始末の失敗を知らせるログ・実行全体の最後の close が失敗しても、残りの段階を実行し、元の例外を出す（Issue #27）
"""
import errno
import itertools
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

from harness_eval import cleanup, isolation, problems, runner  # noqa: E402
from harness_eval.spec import load_profile, load_tasks  # noqa: E402

EX = ROOT / "examples"
FAKE = ROOT / "tests" / "fake_agents"
POSIX_FD = problems._DIR_FD and os.name != "nt" and os.path.isdir("/proc/self/fd")
COST = 1.25
# 後始末の経路の順（報告の読み取り → 報告のハンドル → 一時ホーム → 費用 → --keep none の削除 → キャッシュ → 記録）
READ_POINTS = ("stat", "open", "fstat", "read", "close report file")
CLOSE_POINTS = ("close report dir_fd", "close trial root_fd")
REPORT_POINTS = READ_POINTS + CLOSE_POINTS
OTHER_POINTS = ("release_home", "spend", "remove workdir", "remove stdout.jsonl", "remove stderr.txt", "cache", "record")
POINTS = REPORT_POINTS + OTHER_POINTS
CODES = (errno.EIO, errno.EMFILE, errno.ENOSPC)


def fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def fault(point: str, code: int = errno.EIO) -> OSError:
    return OSError(code, f"{os.strerror(code)} ({point})")


def profile_file(tmp: Path) -> Path:
    prof = tmp / "claude-baseline.yaml"
    prof.write_text((EX / "profiles" / "claude-baseline.yaml").read_text(encoding="utf-8")
                    + f"\nexecutable: [{json.dumps(sys.executable)}, {json.dumps(str(FAKE / 'fake_claude.py'))}]\n"
                    + "sandbox: off\nproblem_report: true\n", encoding="utf-8")
    return prof


class FaultOs:
    """problems の中の os だけを差し替え、指定した段階だけを失敗させる（ほかは本物）。close は fd を閉じてから失敗する（Linux と同じく、
    close が失敗しても fd は解放される）。channel は {段階: 報告の経路の fd}。"""

    def __init__(self, faults: dict[str, BaseException]):
        self.faults, self.report_fds, self.channel = faults, set(), {}

    def __getattr__(self, name: str):
        return getattr(os, name)

    def _fail(self, point: str) -> None:
        if point in self.faults:
            raise self.faults[point]

    def stat(self, path, *a, **k):
        if path == problems.FILENAME:
            self._fail("stat")
        return os.stat(path, *a, **k)

    def open(self, path, *a, **k):
        if path == problems.FILENAME:
            self._fail("open")
        fd = os.open(path, *a, **k)
        if path == problems.FILENAME:
            self.report_fds.add(fd)
        return fd

    def fstat(self, fd):
        if fd in self.report_fds:
            self._fail("fstat")
        return os.fstat(fd)

    def read(self, fd, n):
        if fd in self.report_fds:
            self._fail("read")
        return os.read(fd, n)

    def close(self, fd):
        os.close(fd)
        if fd in self.report_fds:
            self.report_fds.discard(fd)
            self._fail("close report file")
        for point, channel_fd in list(self.channel.items()):
            if fd == channel_fd:
                del self.channel[point]
                self._fail(point)


@unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境・/proc/self/fd がない環境")
class CleanupPath(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he cleanup "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tasks = load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")])
        self.profiles = [load_profile(profile_file(self.tmp))]
        self.n = 0

    def runner(self) -> runner.Runner:
        self.n += 1
        self.logs: list[str] = []
        self.ledger = self.tmp / f"spend-{self.n}.jsonl"
        self.cache = self.tmp / f"cache-{self.n}"
        return runner.Runner(self.tasks, self.profiles,
                             runner.RunOptions(llm=False, use_cache=True, cache_dir=self.cache, keep="none", ledger=self.ledger,
                                               log=self.logs.append), self.tmp / f"out-{self.n}")

    def trial(self, faults: dict[str, BaseException], error: BaseException | None = None, *, rate_limited: bool = False,
              max_cost_usd: float | None = None) -> dict:
        """偽の _execute_in（認証ファイル・報告・生ログ・作業ファイルを置き、報告の経路を開き、$1.25 の有効な結果を返すか error を出す）で
        _one を走らせ、後始末の各段階の結果を返す。faults の段階だけが失敗する（"log" はログ出力）。rate_limited なら再試行の対象の
        結果を返す。"""
        r = self.runner()
        r.opt.max_cost_usd, r.opt.retry_wait_s = max_cost_usd, 0
        task, profile = r.pairs[0]
        fake_os, seen, records = FaultOs(faults), {"solver_calls": 0}, []

        def log(line):
            if "log" in faults:
                raise faults["log"]
            self.logs.append(line)

        r.opt.log = log

        def execute_in(task, profile, trial, key, adapter, tdir, tp):
            seen["solver_calls"] += 1
            auth = tp.config_dir / ".credentials.json"
            auth.write_text('{"accessToken": "x"}', encoding="utf-8")
            runner.Runner._open_report(profile, adapter, tp, {}, [])
            self.assertIsNotNone(tp.report, tp.report_off)
            fake_os.channel = {"close report dir_fd": tp.report.dir_fd, "close trial root_fd": tp.report.root_fd}
            tp.report.path.write_text('{"kind": "other", "message": "x"}\n', encoding="utf-8")
            tp.stdout.write_text("{}\n", encoding="utf-8")
            tp.stderr.write_text("err\n", encoding="utf-8")
            (tp.workdir / "out.txt").write_text("x", encoding="utf-8")
            seen.update(home=tp.home, auth=auth, root=tp.root, channel=tp.report)
            if error is not None:
                raise error
            rec = r._record(task, profile, trial, key, trial_dir=str(tdir))
            rec.cost_usd, rec.cost_source, rec.score, rec.passed = COST, "cli", 1.0, True
            if rate_limited:
                rec.valid, rec.passed, rec.score, rec.error = False, None, None, {"type": "rate_limit", "message": "429"}
            return rec

        real_release, real_spend, real_rmtree, real_unlink = isolation.release_home, runner.append_spend, shutil.rmtree, Path.unlink
        real_put = r._cache_put

        def release_home(tp, log=None):
            real_release(tp, log)  # 消してから失敗する
            if "release_home" in faults:
                raise faults["release_home"]

        def append_spend(*a, **k):
            if "spend" in faults:
                raise faults["spend"]
            real_spend(*a, **k)

        def rmtree(path, *a, **k):
            if Path(path).name == "workdir" and "remove workdir" in faults:
                raise faults["remove workdir"]
            real_rmtree(path, *a, **k)

        def unlink(path, *a, **k):
            if f"remove {path.name}" in faults:
                raise faults[f"remove {path.name}"]
            real_unlink(path, *a, **k)

        def cache_put(*a, **k):
            if "cache" in faults:
                raise faults["cache"]
            real_put(*a, **k)

        def sink(rec):
            records.append(rec)
            if "record" in faults:
                raise faults["record"]

        before = fd_count()
        with mock.patch.object(problems, "os", fake_os), mock.patch.object(r, "_execute_in", execute_in), \
                mock.patch.object(runner, "release_home", release_home), mock.patch.object(runner, "append_spend", append_spend), \
                mock.patch("shutil.rmtree", rmtree), mock.patch.object(Path, "unlink", unlink), mock.patch.object(r, "_cache_put", cache_put):
            try:
                seen["rec"] = r._one(task, profile, 0, sink)
            except BaseException as e:
                seen["raised"] = e
        seen.update(fds=(before, fd_count()), records=records, spent=r.spent, logs=list(self.logs),
                    ledger=[json.loads(x)["usd"] for x in self.ledger.read_text(encoding="utf-8").splitlines()] if self.ledger.exists() else [],
                    cached=sorted(self.cache.glob("*.json")) if self.cache.exists() else [])
        return seen

    def check(self, faults: dict[str, BaseException]) -> None:
        seen = self.trial(faults)
        # どの段階が失敗しても: FD は戻り、ハンドルは閉じ、一時ホーム・認証ファイルは消え、費用と記録は確定する
        self.assertEqual(seen["fds"][0], seen["fds"][1])
        self.assertEqual((seen["channel"].dir_fd, seen["channel"].root_fd), (-1, -1))
        self.assertFalse(seen["auth"].exists())
        self.assertFalse(seen["home"].exists())
        self.assertEqual(seen["spent"], COST)
        self.assertEqual(seen["ledger"], [] if "spend" in faults else [COST])
        self.assertEqual(len(seen["records"]), 1)
        rec = seen["records"][0]
        self.assertEqual(rec.cost_usd, COST)
        # --keep none の削除は、失敗した段階のもの以外すべて行う
        for name in ("workdir", "stdout.jsonl", "stderr.txt"):
            self.assertEqual((seen["root"] / name).exists(), f"remove {name}" in faults, name)
        # 報告の経路の失敗は io_error として記録し、キャッシュに保存しない（ほかの段階の失敗では報告はそのまま）
        p = rec.meta["problems"]
        reported = [x for x in REPORT_POINTS if x in faults]
        if reported:
            self.assertEqual(p["rejected"], problems.IO_ERROR, p)
            self.assertEqual(p["count"], 0 if any(x in faults for x in READ_POINTS) else 1, p)
            for x in CLOSE_POINTS:
                self.assertEqual(any(e.startswith(x) for e in p.get("io_errors", [])), x in faults, p)
        else:
            self.assertEqual((p["rejected"], p["count"]), (None, 1), p)
        self.assertEqual(len(seen["cached"]), 0 if reported or "cache" in faults else 1)
        # ほかの段階の失敗は、すべての段階を実行したあとに出す（中断を優先し、なければ経路の順で最初のもの）。ログにも残す
        others = [faults[x] for x in OTHER_POINTS if x in faults]
        if others:
            fatal = [e for e in others if not isinstance(e, Exception)]
            self.assertIs(seen.get("raised"), (fatal or others)[0])
        else:
            self.assertNotIn("raised", seen)
            self.assertIs(seen["rec"], rec)
        for x in OTHER_POINTS:
            if x in faults:
                self.assertTrue(any(f"（{x}:" in line for line in seen["logs"]), (x, seen["logs"]))

    def test_every_single_failure_point_with_every_errno(self):
        for point, code in itertools.product(POINTS, CODES):
            with self.subTest(point=point, errno=errno.errorcode[code]):
                self.check({point: fault(point, code)})

    def test_every_pair_of_failure_points(self):
        for a, b in itertools.combinations(POINTS, 2):
            with self.subTest(points=(a, b)):
                self.check({a: fault(a), b: fault(b, errno.EMFILE)})

    def test_first_middle_last_and_all_points_together(self):
        for points in ((POINTS[0],), (POINTS[len(POINTS) // 2],), (POINTS[-1],), (CLOSE_POINTS[0], OTHER_POINTS[-1]),
                       CLOSE_POINTS + OTHER_POINTS, POINTS):
            with self.subTest(points=points):
                self.check({x: fault(x) for x in points})

    def test_interrupt_in_a_cleanup_step_still_runs_every_step_and_is_raised(self):
        for point in OTHER_POINTS:
            with self.subTest(point=point):
                self.check({point: KeyboardInterrupt(), "close report dir_fd": fault("close report dir_fd")})
        with self.subTest(point="spend + record"):
            self.check({"spend": fault("spend"), "record": KeyboardInterrupt()})

    def test_interrupt_while_closing_a_report_handle_is_raised_after_cleanup(self):
        """報告のハンドル・報告ファイルを閉じる途中（と報告ファイルを読む途中）の中断（Ctrl-C）は io_error として飲み込まず出す。
        ほかの後始末はすべて行い、費用と記録を確定してから出す。"""
        for point in CLOSE_POINTS + ("close report file", "read"):
            with self.subTest(point=point):
                stop = KeyboardInterrupt()
                seen = self.trial({point: stop})
                self.assertIs(seen.get("raised"), stop)
                self.assertEqual(seen["fds"][0], seen["fds"][1])
                self.assertFalse(seen["auth"].exists())
                self.assertFalse(seen["home"].exists())
                self.assertEqual(seen["cached"], [])
                self.assert_accounted(seen)
                self.assertEqual(seen["records"][0].meta["problems"]["rejected"], problems.IO_ERROR)

    def assert_accounted(self, seen: dict, ledger: tuple[float, ...] = (COST,)) -> None:
        """費用・台帳・試行の記録が 1 回ずつ確定し、--keep none の削除も済んでいる。"""
        self.assertEqual((seen["spent"], seen["ledger"], len(seen["records"])), (COST, list(ledger), 1))
        for name in ("workdir", "stdout.jsonl", "stderr.txt"):
            self.assertFalse((seen["root"] / name).exists(), name)

    def test_failed_or_interrupted_accounting_is_raised_instead_of_retrying(self):
        """rate_limit の試行の台帳への書き込みが失敗・中断したら、予算の判定や再試行に進まず、その試行を記録してから出す（Issue #25）。"""
        for stop, budget in itertools.product((fault("spend", errno.ENOSPC), KeyboardInterrupt()), (1.0, None)):
            with self.subTest(stop=type(stop).__name__, budget=budget):
                seen = self.trial({"spend": stop}, rate_limited=True, max_cost_usd=budget)
                self.assertIs(seen.get("raised"), stop)
                self.assertEqual(seen["solver_calls"], 1)
                self.assert_accounted(seen, ledger=())
                self.assertEqual(seen["records"][0].error["type"], "rate_limit")

    def test_budget_stop_before_a_retry_still_cleans_up_the_failed_attempt(self):
        """失敗のない rate_limit の試行のあと予算に達して早く抜けるときも、その試行の --keep none の削除を済ませる（Issue #25）。"""
        seen = self.trial({}, rate_limited=True, max_cost_usd=1.0)
        self.assertNotIn("raised", seen)
        self.assertEqual((seen["solver_calls"], seen["records"][0].error["type"]), (1, "budget_stop"))
        self.assert_accounted(seen)

    def test_failing_log_does_not_skip_accounting(self):
        """報告のハンドルの close が EIO で、それを知らせるログも ENOSPC で失敗しても、費用・削除・記録を済ませてから出す（Issue #27）。
        再試行を知らせるログが失敗したときも、その試行を記録する。"""
        for faults, rate_limited in (({"close report dir_fd": fault("close report dir_fd")}, False), ({}, True)):
            with self.subTest(faults=list(faults), rate_limited=rate_limited):
                full = fault("log", errno.ENOSPC)
                seen = self.trial({**faults, "log": full}, rate_limited=rate_limited)
                self.assertIs(seen.get("raised"), full)
                self.assertEqual(seen["solver_calls"], 1)
                self.assert_accounted(seen)

    def test_failing_log_does_not_replace_the_original_error(self):
        for original in (RuntimeError("boom"), KeyboardInterrupt()):
            with self.subTest(original=type(original).__name__):
                seen = self.trial({"release_home": fault("release_home"), "log": fault("log", errno.ENOSPC)}, original)
                self.assertIs(seen.get("raised"), original)

    def test_report_file_is_closed_when_reading_is_interrupted(self):
        """読む途中の Ctrl-C・MemoryError でも報告ファイルの FD を閉じ、閉じる失敗でその例外を置き換えない（Issue #26）。"""
        path = self.tmp / problems.FILENAME
        path.write_text("x", encoding="utf-8")
        dfd = os.open(self.tmp, os.O_RDONLY)
        self.addCleanup(os.close, dfd)
        for stop, closing in itertools.product((KeyboardInterrupt(), MemoryError()), ({}, {"close report file": fault("close")})):
            with self.subTest(stop=type(stop).__name__, closing=list(closing)):
                before = fd_count()
                with mock.patch.object(problems, "os", FaultOs({"read": stop, **closing})), self.assertRaises(type(stop)) as cm:
                    problems._read_file(problems.FILENAME, 10, dfd)
                self.assertIs(cm.exception, stop)
                self.assertEqual(fd_count(), before)

    def test_original_error_is_never_replaced_by_cleanup_failures(self):
        """試行が例外で終わったときも、報告のハンドルを閉じ、一時ホームを消し、その例外を出す（閉じる失敗・一時ホームの失敗で置き換えない。
        失敗はログと注記に残す）。"""
        every = CLOSE_POINTS + ("release_home",)
        for make in (lambda: RuntimeError("boom"), KeyboardInterrupt, lambda: OSError(errno.EIO, "solver io")):
            for chosen in ((), CLOSE_POINTS[:1], ("release_home",), every):
                error = make()
                with self.subTest(error=type(error).__name__, faults=chosen):
                    seen = self.trial({x: fault(x) for x in chosen}, error)
                    self.assertIs(seen.get("raised"), error)
                    self.assertEqual(seen["fds"][0], seen["fds"][1])
                    self.assertFalse(seen["auth"].exists())
                    self.assertFalse(seen["home"].exists())
                    self.assertEqual(seen["cached"], [])
                    for x in chosen:
                        self.assertTrue(any(f"（{x}:" in line for line in seen["logs"]), (x, seen["logs"]))
                        if hasattr(error, "add_note"):
                            self.assertTrue(any(x in n for n in getattr(error, "__notes__", [])), x)

    def test_close_failure_while_disabling_the_report_is_kept_in_the_reason(self):
        """報告の経路を開いたあとに失敗して報告を無効にするとき、ハンドルを閉じる失敗は無効の理由に足す（元の理由を置き換えない）。"""
        r = self.runner()
        _, profile = r.pairs[0]
        tp = isolation.make_trial_paths(self.tmp / "disable", ".claude")
        fake_os = FaultOs({"close report dir_fd": fault("close report dir_fd")})
        adapter = mock.Mock()
        adapter.report_args.side_effect = RuntimeError("no args")
        real_open = problems.open_channel

        def open_channel(*a, **k):
            ch = real_open(*a, **k)
            fake_os.channel = {"close report dir_fd": ch.dir_fd}
            return ch

        before = fd_count()
        with mock.patch.object(problems, "os", fake_os), mock.patch.object(problems, "open_channel", open_channel):
            runner.Runner._open_report(profile, adapter, tp, {}, [])
        self.assertEqual(fd_count(), before)
        self.assertIsNone(tp.report)
        self.assertTrue(tp.report_off.startswith("RuntimeError: no args"), tp.report_off)
        self.assertIn("close report dir_fd", tp.report_off)


@unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境・/proc/self/fd がない環境")
class CleanupPathEndToEnd(unittest.TestCase):
    """偽 CLI を使った実行全体: 正常に終わった試行のあと報告のハンドルの close が EIO で失敗しても、実行は終わり、試行の記録・費用・
    --keep none の削除は行われ、その試行は io_error として記録されてキャッシュに保存されない。"""

    def test_close_failure_after_a_good_run(self):
        tmp = Path(tempfile.mkdtemp(prefix="he cleanup e2e "))
        self.addCleanup(shutil.rmtree, tmp, True)
        logs: list[str] = []
        r = runner.Runner(load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")]), [load_profile(profile_file(tmp))],
                          runner.RunOptions(llm=False, use_cache=True, cache_dir=tmp / "cache", keep="none", ledger=tmp / "spend.jsonl",
                                            log=logs.append), tmp / "out")
        fake_os = FaultOs({"close report dir_fd": fault("close report dir_fd")})
        real_open = problems.open_channel

        def open_channel(*a, **k):
            ch = real_open(*a, **k)
            fake_os.channel = {"close report dir_fd": ch.dir_fd}
            return ch

        before = fd_count()
        with mock.patch.object(problems, "os", fake_os), mock.patch.object(problems, "open_channel", open_channel):
            run_dir, records, summary = r.run()
        self.assertEqual(fd_count(), before)
        (rec,) = [json.loads(x) for x in (run_dir / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        p = rec["meta"]["problems"]
        self.assertEqual(p["rejected"], problems.IO_ERROR)
        self.assertTrue(p["io_errors"][0].startswith("close report dir_fd"), p)
        self.assertTrue(rec["valid"] and rec["passed"], rec)
        self.assertEqual(list((tmp / "cache").glob("*.json")) if (tmp / "cache").exists() else [], [])
        for name in ("stdout.jsonl", "stderr.txt", "workdir"):
            self.assertFalse((Path(rec["trial_dir"]) / name).exists(), name)
        self.assertAlmostEqual(summary["meta"]["spent_usd_this_run"], rec["cost_usd"] or 0.0)
        if rec["cost_usd"]:
            self.assertEqual([json.loads(x)["usd"] for x in (tmp / "spend.jsonl").read_text(encoding="utf-8").splitlines()],
                             [rec["cost_usd"]])
        self.assertTrue(any("報告のハンドルを閉じられません" in x for x in logs), logs)


class RunKeepsTheOriginalError(unittest.TestCase):
    """実行全体の最後（中断のログ・trials.jsonl の close）が失敗しても、中断の処理を続け、元の例外を出す（Issue #27）。"""

    def run_with(self, original: BaseException | None, log_error: BaseException | None = None) -> tuple:
        tmp = Path(tempfile.mkdtemp(prefix="he run end "))
        self.addCleanup(shutil.rmtree, tmp, True)

        def log(line):
            if log_error is not None:
                raise log_error

        r = runner.Runner(load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")]), [load_profile(profile_file(tmp))],
                          runner.RunOptions(llm=False, use_cache=False, log=log), tmp / "out")
        real_open, files = Path.open, []

        def open_(path, *a, **k):
            fh = real_open(path, *a, **k)
            if path.name != "trials.jsonl" or files:
                return fh
            files.append(mock.Mock(wraps=fh))
            files[0].close.side_effect = lambda: (fh.close(), (_ for _ in ()).throw(fault("close trials.jsonl")))
            return files[0]

        with mock.patch.object(r, "_one", side_effect=original), mock.patch.object(Path, "open", open_), \
                mock.patch.object(runner, "kill_running") as kill, self.assertRaises(BaseException) as cm:
            r.run()
        self.assertEqual(files[0].close.call_count, 1)
        return cm.exception, r, kill

    def test_close_failure_does_not_replace_the_original_error(self):
        for log_error in (None, fault("log", errno.ENOSPC)):
            for original in (RuntimeError("boom"), KeyboardInterrupt()):
                with self.subTest(original=type(original).__name__, log_error=log_error):
                    raised, r, kill = self.run_with(original, log_error)
                    self.assertIs(raised, original)
                    stopped = isinstance(original, KeyboardInterrupt)  # 中断のログが失敗しても、実行中のエージェントを止める
                    self.assertEqual((r.interrupted.is_set(), kill.called), (stopped, stopped))

    def test_close_failure_alone_is_raised(self):
        self.assertIn("close trials.jsonl", str(self.run_with(None)[0]))


class StepsUnit(unittest.TestCase):
    """cleanup.run_steps・settle の単体テスト（失敗は集めて、すべての段階を実行してから出す）。"""

    def test_every_step_runs_and_failures_are_collected_in_order(self):
        for n in range(1, 6):
            for failing in itertools.chain.from_iterable(itertools.combinations(range(n), k) for k in range(n + 1)):
                with self.subTest(n=n, failing=failing):
                    ran: list[int] = []

                    def step(i, failing=failing, ran=ran, n=n):
                        ran.append(i)
                        if i in failing:
                            raise KeyboardInterrupt() if i == n - 1 else OSError(errno.EIO, str(i))

                    failures = cleanup.run_steps((f"s{i}", lambda i=i: step(i)) for i in range(n))
                    self.assertEqual(ran, list(range(n)))
                    self.assertEqual([f.step for f in failures], [f"s{i}" for i in failing])

    def test_settle_keeps_the_original_and_prefers_interrupts(self):
        logs: list[str] = []
        a, b = cleanup.Failure("a", OSError(errno.EIO, "a")), cleanup.Failure("b", KeyboardInterrupt())
        original = RuntimeError("orig")
        with self.assertRaises(RuntimeError) as cm:
            cleanup.settle([a, b], original, logs.append)
        self.assertIs(cm.exception, original)
        with self.assertRaises(KeyboardInterrupt):
            cleanup.settle([a, b], None, logs.append)
        with self.assertRaises(OSError):
            cleanup.settle([a], None, logs.append)
        cleanup.settle([], None, logs.append)
        self.assertEqual(len(logs), 5)


if __name__ == "__main__":
    unittest.main()
