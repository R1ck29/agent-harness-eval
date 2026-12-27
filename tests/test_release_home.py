"""一時ホームの削除の失敗を見落とさない（Issue #29）。実際の削除（os.unlink・os.rmdir）を失敗させ、release_home そのものは差し替えない。"""
import errno
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness_eval import isolation, problems, runner
from harness_eval.credentials import Lent
from harness_eval.spec import load_profile, load_tasks
from test_cleanup_paths import EX, POSIX_FD, profile_file

AUTH = ".credentials.json"


class RemoveTree(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he release "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tp = isolation.make_trial_paths(self.tmp / "t", ".claude")
        self.auth = self.tp.config_dir / AUTH
        self.auth.write_text("{}", encoding="utf-8")
        (self.tp.home / "other.txt").write_text("x", encoding="utf-8")
        self.logs: list[str] = []

    def lend(self):
        self.tp.lent.append(Lent("claude_code", self.tmp / "src", self.auth, ""))

    def undeletable(self, name: str, error: OSError):
        """名前が name のファイルだけ、os.unlink が失敗する。"""
        real = os.unlink

        def unlink(path, *a, **k):
            if Path(os.fsdecode(path)).name == name:
                raise error
            return real(path, *a, **k)
        return mock.patch.object(os, "unlink", unlink)

    def test_everything_is_removed(self):
        self.lend()
        self.assertEqual(isolation.release_home(self.tp, self.logs.append), [])
        self.assertFalse(self.tp.home.exists() or self.tp.tmp.exists())
        self.assertEqual((self.tp.lent, self.logs), ([], []))
        self.assertEqual(isolation.release_home(self.tp, self.logs.append), [])  # もうなくても失敗にしない

    def test_leftover_credentials_are_returned_as_a_failure(self):
        """複製した認証ファイルを消せなければ失敗を返す。ほかのファイルは消す。"""
        self.lend()
        with self.undeletable(AUTH, PermissionError(errno.EACCES, "denied")):
            (failure,) = isolation.release_home(self.tp, self.logs.append)
        self.assertEqual(failure.step, f"remove {self.auth}")  # 利用者が消せるよう、場所の全体を出す
        self.assertIsInstance(failure.error, PermissionError)
        self.assertTrue(self.auth.exists())
        self.assertFalse((self.tp.home / "other.txt").exists() or self.tp.tmp.exists())

    def test_leftover_without_credentials_is_only_logged(self):
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")):
            self.assertEqual(isolation.release_home(self.tp, self.logs.append), [])
        self.assertEqual(len(self.logs), 1)
        self.assertIn("denied", self.logs[0])
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")):  # ログの失敗は、呼び出し側の結果を失わせない
            self.assertEqual(isolation.release_home(self.tp, mock.Mock(side_effect=OSError(errno.ENOSPC, "full"))), [])

    def test_a_link_left_in_place_of_the_home_is_a_failure(self):
        """一時ホームがリンクに差し替えられていたら、リンク先は消さず、失敗にする（複製した認証は移された先に残りうる）。"""
        self.lend()
        moved = self.tmp / "moved"
        self.tp.home.rename(moved)
        try:
            self.tp.home.symlink_to(moved, target_is_directory=True)
        except OSError:
            self.skipTest("リンクを作れない環境")
        self.assertEqual(len(isolation.release_home(self.tp, self.logs.append)), 1)
        self.assertTrue((moved / ".claude" / AUTH).exists())

    def test_credentials_behind_a_link_are_not_deleted(self):
        """設定フォルダを本物の設定フォルダへのリンクに差し替えられても、本物の認証ファイルは消さない。"""
        self.lend()
        real = self.tmp / "real"
        real.mkdir()
        (real / AUTH).write_text("real", encoding="utf-8")
        shutil.rmtree(self.tp.config_dir)
        try:
            self.tp.config_dir.symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("リンクを作れない環境")
        isolation.release_home(self.tp, self.logs.append)
        self.assertEqual((real / AUTH).read_text(encoding="utf-8"), "real")

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "権限で削除が失敗しない環境（Windows・root）")
    def test_unwritable_directories_are_removed(self):
        """solver が書き込み・読み取り不可にしたフォルダ（Go のモジュールキャッシュなど）も、権限を直して消す。"""
        self.lend()
        for name, mode in (("readonly", 0o555), ("closed", 0)):
            d = self.tp.home / name / "sub"
            d.mkdir(parents=True)
            (d / "f").write_text("x", encoding="utf-8")
            for x in (d, d.parent):
                x.chmod(mode)
        self.assertEqual(isolation.release_home(self.tp, self.logs.append), [])
        self.assertFalse(self.tp.home.exists())

    def test_recursion_error_is_a_failure_and_credentials_are_gone(self):
        """とても深いフォルダで rmtree が RecursionError を出しても（3.12 まで）、例外にせず、認証は先に消しておく。"""
        real = shutil.rmtree

        def rmtree(path, *a, **k):
            if Path(path) == self.tp.home:
                raise RecursionError("too deep")
            return real(path, *a, **k)

        for lent in (True, False):
            with self.subTest(lent=lent), mock.patch.object(shutil, "rmtree", rmtree):
                if lent:
                    self.lend()
                left = isolation.release_home(self.tp, self.logs.append)
                self.assertEqual([type(f.error) for f in left], [RecursionError] if lent else [])
                self.assertFalse(self.auth.exists() or self.tp.tmp.exists())
        self.assertIn("too deep", self.logs[0])

    def test_interrupt_while_logging_is_not_swallowed(self):
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")), self.assertRaises(KeyboardInterrupt):
            isolation.release_home(self.tp, mock.Mock(side_effect=KeyboardInterrupt()))

    def test_a_retry_does_not_start_with_leftovers(self):
        (self.tp.workdir / "stale.txt").write_text("x", encoding="utf-8")
        with self.undeletable("stale.txt", PermissionError(errno.EACCES, "denied")), self.assertRaisesRegex(RuntimeError, "stale.txt"):
            isolation.make_trial_paths(self.tp.root, ".claude")

    @unittest.skipIf(os.name == "nt", "POSIX の権限")
    def test_permissions_outside_the_tree_are_not_changed(self):
        outside = self.tmp / "outside"
        outside.mkdir(mode=0o500)
        (self.tp.home / "link").symlink_to(outside, target_is_directory=True)
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")):
            isolation.release_home(self.tp, self.logs.append)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o500)

    def test_discard_home_warns_instead_of_raising(self):
        """判定・harvest・改善役は、費用を確定する前なので例外にせず、認証が残りうることを知らせる。"""
        self.lend()
        with self.undeletable(AUTH, PermissionError(errno.EACCES, "denied")):
            isolation.discard_home(self.tp, self.logs.append)
        self.assertEqual(len(self.logs), 1)
        self.assertIn("認証ファイルが残っている可能性", self.logs[0])


class RunnerReportsLeftovers(unittest.TestCase):
    def run_one(self, lent: bool):
        """認証の複製を消せない試行を _one で走らせる。戻り値: (出た例外, 記録, ログ, 確定した費用)。"""
        tmp = Path(tempfile.mkdtemp(prefix="he leftover "))
        self.addCleanup(shutil.rmtree, tmp, True)
        logs, records, real = [], [], os.unlink
        r = runner.Runner(load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")]), [load_profile(profile_file(tmp))],
                          runner.RunOptions(llm=False, use_cache=False, keep="none", ledger=tmp / "spend.jsonl", log=logs.append), tmp / "out")
        task, profile = r.pairs[0]

        def execute_in(task, profile, trial, key, adapter, tdir, tp):
            auth = tp.config_dir / AUTH
            auth.write_text("{}", encoding="utf-8")
            if lent:
                tp.lent.append(Lent("claude_code", tmp / "src", auth, ""))
            rec = r._record(task, profile, trial, key, trial_dir=str(tdir))
            rec.cost_usd, rec.cost_source, rec.score, rec.passed = 1.25, "cli", 1.0, True
            return rec

        def unlink(path, *a, **k):
            if Path(os.fsdecode(path)).name == AUTH:
                raise PermissionError(errno.EACCES, "denied")
            return real(path, *a, **k)

        raised = None
        with mock.patch.object(r, "_execute_in", execute_in), mock.patch.object(os, "unlink", unlink):
            try:
                r._one(task, profile, 0, records.append)
            except OSError as e:
                raised = e
        return raised, records, logs, r.spent

    def test_leftover_credentials_stop_the_run_after_accounting(self):
        raised, records, logs, spent = self.run_one(lent=True)
        self.assertIsInstance(raised, PermissionError)
        self.assertEqual((len(records), spent), (1, 1.25))
        self.assertTrue(any(AUTH in x for x in logs), logs)

    def test_other_leftovers_do_not_stop_the_run(self):
        raised, records, logs, spent = self.run_one(lent=False)
        self.assertIsNone(raised)
        self.assertEqual((len(records), spent), (1, 1.25))
        self.assertTrue(any("一時ホームを消しきれません" in x for x in logs), logs)


@unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境・/proc/self/fd がない環境")
class OpenChannelKeepsTheFirstError(unittest.TestCase):
    def test_mkdir_failure_is_not_replaced_by_a_close_failure(self):
        """報告先のフォルダを作れなかった理由を、続く一時ホームのハンドルの close の失敗で上書きしない（Issue #29）。"""
        tmp = Path(tempfile.mkdtemp(prefix="he open "))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "home").mkdir()
        full = OSError(errno.ENOSPC, "mkdir failed")

        class Os:
            def __getattr__(self, name):
                return getattr(os, name)

            def mkdir(self, *a, **k):
                raise full

            def close(self, fd):
                os.close(fd)
                raise OSError(errno.EIO, "close failed")

        before = len(os.listdir("/proc/self/fd"))
        with mock.patch.object(problems, "os", Os()), self.assertRaises(OSError) as cm:
            problems.open_channel(tmp, tmp / "home", {}, {}, [])
        self.assertIs(cm.exception, full)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


if __name__ == "__main__":
    unittest.main()
