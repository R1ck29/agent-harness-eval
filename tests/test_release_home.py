"""一時ホームの削除の失敗を見落とさない（Issue #29）。実際の削除（os.unlink・os.rmdir）を失敗させ、release_home そのものは差し替えない。"""
import errno
import os
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Iterator
from unittest import mock

from harness_eval import isolation, problems, runner
from harness_eval.credentials import Lent
from harness_eval.spec import load_profile, load_tasks
from fd_helpers import fd_count
from test_cleanup_paths import EX, POSIX_FD, profile_file

try:
    import resource
except ImportError:  # Windows
    resource = None

AUTH = ".credentials.json"


@contextmanager
def few_files() -> Iterator[None]:
    """開けるファイルの数の上限を下げる（1 段ごとに開いたままにすると、深いフォルダで足りなくなる）。"""
    if resource is None:
        yield
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def before_deleting(name: str, action: Callable[[], object]):
    """名前が name のファイルを消す・改名する直前に action を呼ぶ（例外を出せば消せない）。"""
    def hook(real):
        def call(path, *a, **k):
            if Path(os.fsdecode(path)).name == name:
                action()
            return real(path, *a, **k)
        return call
    return mock.patch.multiple(os, unlink=hook(os.unlink), rename=hook(os.rename))


class RemoveTree(unittest.TestCase):
    pinned = isolation._DIR_FD  # フォルダを記述子で固定して消す方式か
    depth = 3000 if pinned else 50
    swap_points = ("open", "stat", "lstat", "listdir", "unlink", "rename", "rmdir", "chmod")  # 消す操作の直前も含む

    def setUp(self):
        patch = mock.patch.object(isolation, "_DIR_FD", self.pinned)
        patch.start()
        self.addCleanup(patch.stop)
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
        return before_deleting(name, mock.Mock(side_effect=error))

    def check_release(self) -> None:
        self.logs.clear()
        self.assertEqual(isolation.release_home(self.tp, self.logs.append), [])
        self.assertEqual(self.logs, [])
        self.assertFalse(self.tp.home.exists() or self.tp.tmp.exists())
        self.assertEqual(self.tp.lent, [])

    def check_missing(self) -> None:
        self.logs.clear()
        self.assertEqual(isolation.release_home(self.tp, self.logs.append), [])
        self.assertEqual(len(self.logs), 1)
        self.assertIn(str(self.auth), self.logs[0])
        self.assertIn("複製した認証ファイルがありません", self.logs[0])
        self.assertIn("移されて", self.logs[0])
        self.assertFalse(self.tp.home.exists() or self.tp.tmp.exists())
        self.assertEqual(self.tp.lent, [])

    def test_everything_is_removed(self):
        self.lend()
        self.check_release()
        self.assertFalse(self.auth.exists())
        self.check_release()  # もうなくても失敗にしない

    def test_leftover_credentials_are_returned_as_a_failure(self):
        """複製した認証ファイルを消せなければ失敗を返す。ほかのファイルは消す。"""
        self.lend()
        with self.undeletable(AUTH, PermissionError(errno.EACCES, "denied")):
            left = isolation.release_home(self.tp, self.logs.append)
        if self.pinned:
            (failure,) = left
            self.assertEqual(failure.step, f"remove {self.auth}")
            self.assertIsInstance(failure.error, PermissionError)
        else:
            self.assertEqual(left, [])
            self.assertEqual(len(self.logs), 1)
            self.assertIn(str(self.auth), self.logs[0])
            self.assertIn("denied", self.logs[0])
        self.assertTrue(self.auth.exists())
        self.assertFalse((self.tp.home / "other.txt").exists())
        self.assertFalse(self.tp.tmp.exists())

    def check_unsafe_release(self) -> None:
        self.logs.clear()
        left = isolation.release_home(self.tp, self.logs.append)
        if self.pinned:
            self.assertEqual(len(left), 1)
        else:
            self.assertEqual(left, [])
            self.assertEqual(len(self.logs), 1)
            self.assertIn("複製した認証ファイルが残っている可能性", self.logs[0])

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
        self.check_unsafe_release()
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

    def link(self, where: Path, target: Path) -> None:
        try:
            where.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("リンクを作れない環境")

    def external(self) -> Path:
        """試行と同じ名前のフォルダを持つ、試行の外のフォルダ。"""
        outside = self.tmp / "outside"
        for name in ("home/.claude", "tmp"):
            (outside / name).mkdir(parents=True)
            (outside / name / AUTH).write_text("real", encoding="utf-8")
        return outside

    def assert_untouched(self, outside: Path) -> None:
        for name in ("home/.claude", "tmp"):
            self.assertEqual((outside / name / AUTH).read_text(encoding="utf-8"), "real")

    def test_a_trial_root_replaced_by_a_link_is_not_followed(self):
        """試行ルートを外のフォルダへのリンクに差し替えられても、外の home/・tmp/ は消さず、失敗にする（PR #45 レビュー r1）。"""
        outside, moved = self.external(), self.tmp / "moved"
        self.tp.root.rename(moved)
        self.link(self.tp.root, outside)
        for lent in (True, False):
            with self.subTest(lent=lent):
                if lent:
                    self.lend()
                left = isolation.release_home(self.tp, self.logs.append)
                self.assertEqual(bool(left), lent and self.pinned)
                if not left:
                    self.assertIn(str(self.tp.home), self.logs[-1])
                self.assert_untouched(outside)
        self.assertTrue(self.logs)  # 認証を複製していなくても、消せなかったことはログに残す
        self.lend()
        isolation.discard_home(self.tp, self.logs.append)
        self.assert_untouched(outside)
        self.assertTrue((moved / "home" / ".claude" / AUTH).exists())

    def swap_before(self, k: int, folder: Path, target: Path, moved: Path):
        """k 回目のファイル操作の直前に、folder を moved へ移して target へのリンクに差し替える。戻り値: (patch, 差し替えたか)。"""
        count, done = [0], []

        def hook(real):
            def call(*a, **kw):
                count[0] += 1
                if count[0] == k:
                    done.append(True)
                    try:
                        folder.rename(moved)
                    except PermissionError:
                        if os.name == "nt":  # 開いたフォルダを Windows が保護した
                            return real(*a, **kw)
                        raise
                    self.link(folder, target)
                return real(*a, **kw)
            return call
        fake = {name: hook(getattr(os, name)) for name in self.swap_points}
        return mock.patch.multiple(os, **fake), done

    def test_a_folder_swapped_at_any_moment_is_not_followed(self):
        """どのファイル操作の直前に試行ルート・一時ホーム・設定フォルダを外へのリンクに差し替えられても、外のファイルを消さない。
        複製した認証が移動先に残ったら失敗にする（PR #45 レビュー r2）。"""
        outside = self.external()
        for which, target in (("root", outside), ("home", outside / "home"), ("config_dir", outside / "home" / ".claude")):
            for k in range(1, 1000):
                with self.subTest(which=which, k=k):
                    self.tp = isolation.make_trial_paths(self.tmp / f"{which}{k}", ".claude")
                    self.auth = self.tp.config_dir / AUTH
                    self.auth.write_text("{}", encoding="utf-8")
                    self.lend()
                    moved = self.tmp / f"moved-{which}{k}"
                    patch, done = self.swap_before(k, getattr(self.tp, which), target, moved)
                    self.logs.clear()
                    with patch:
                        left = isolation.release_home(self.tp, self.logs.append)
                    self.assert_untouched(outside)
                    if not self.pinned:
                        self.assertEqual(left, [])
                    if list(moved.rglob(AUTH)):
                        self.assertTrue(left if self.pinned else self.logs, "認証が残ったのに報告しなかった")
                if not done:
                    break
            self.assertGreater(k, 5)

    def test_a_trial_root_replaced_right_before_the_removal_is_not_followed(self):
        """試行ルートを確かめたあと、消す直前に外へのリンクに差し替えられても、外には触れない。記述子で固定できる環境では、
        確かめたフォルダのほうを消す（PR #45 レビュー r2）。"""
        outside, moved, real = self.external(), self.tmp / "moved", os.listdir

        def listdir(path):
            if not moved.exists():
                try:
                    self.tp.root.rename(moved)
                except PermissionError:
                    if os.name == "nt":
                        return real(path)
                    raise
                self.link(self.tp.root, outside)
            return real(path)

        self.lend()
        with mock.patch.object(os, "listdir", listdir):
            left = isolation.release_home(self.tp, self.logs.append)
        self.assertEqual(moved.exists(), os.name != "nt")
        self.assert_untouched(outside)
        self.assertEqual(left, [])
        root = moved if moved.exists() else self.tp.root
        self.assertFalse((root / "home").exists())
        self.assertFalse((root / "tmp").exists())

    def test_a_trial_root_replaced_by_another_folder_is_not_emptied(self):
        """リンクではなく別の本物のフォルダに差し替えられていても、試行の開始時に作ったものでなければ消さない。"""
        outside = self.external()
        self.tp.root.rename(self.tmp / "moved")
        outside.rename(self.tp.root)
        self.lend()
        self.check_unsafe_release()
        self.lend()
        isolation.discard_home(self.tp, self.logs.append)
        self.assert_untouched(self.tp.root)

    @unittest.skipIf(os.name == "nt", "POSIX の権限")
    def test_a_folder_whose_permissions_cannot_be_changed_is_still_removed(self):
        """権限を直せない（他人のものなど）フォルダでも、空で読めるなら消す。"""
        (self.tp.home / "foreign").mkdir(mode=0o555)
        self.lend()
        with mock.patch.object(os, "chmod", side_effect=PermissionError(errno.EPERM, "not owner")):
            self.check_release()
        self.assertFalse((self.tp.home / "foreign").exists())

    @unittest.skipIf(os.name == "nt", "削除の途中のフォルダの名前を変えられない環境")
    def test_a_trial_root_replaced_before_the_retry_is_not_followed(self):
        """1 回目の削除が失敗したあと、権限を直してもう一度消す前に試行ルートを差し替えられても、外のフォルダには触れない。"""
        outside, moved = self.external(), self.tmp / "moved"

        def swap_and_fail():
            if not moved.exists():
                self.tp.root.rename(moved)
                self.link(self.tp.root, outside)
            raise PermissionError(errno.EACCES, "denied")

        self.lend()
        with before_deleting("other.txt", swap_and_fail):
            self.check_unsafe_release()
        self.assertTrue(moved.exists())
        self.assertFalse((moved / "home" / ".claude" / AUTH).exists())
        self.assert_untouched(outside)

    def test_a_config_dir_swapped_right_before_the_unlink_is_not_followed(self):
        """検査のあと、消す直前に設定フォルダを本物へのリンクに差し替えられても、本物は消さない（PR #45 レビュー r1・再設計 r1）。
        固定したフォルダからだけ複製を消す。"""
        outside, moved = self.external(), self.tmp / "moved"

        def swap():
            if not moved.exists():
                try:
                    self.tp.config_dir.rename(moved)
                except PermissionError:
                    if os.name == "nt":
                        return
                    raise
                self.link(self.tp.config_dir, outside / "home" / ".claude")

        self.lend()
        with before_deleting(AUTH, swap):
            left = isolation.release_home(self.tp, self.logs.append)
        self.assertEqual(moved.exists(), os.name != "nt")
        self.assert_untouched(outside)
        self.assertEqual(left, [])
        self.assertFalse((moved / AUTH).exists())
        if not self.pinned and moved.exists():
            self.assertIn(str(self.tp.config_dir), self.logs[0])
            self.assertTrue(self.auth.exists())
        else:
            self.assertFalse(self.auth.exists())

    def test_a_workdir_behind_a_replaced_trial_root_is_not_removed(self):
        """--keep none の作業フォルダの削除でも、試行ルートを外へのリンクに差し替えられていたら、外の workdir には触れず失敗にする
        （PR #45 再設計 r1）。"""
        outside = self.tmp / "outside"
        locked = outside / "workdir" / "locked"
        locked.mkdir(parents=True)
        (locked / "keep.txt").write_text("real", encoding="utf-8")
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        mode = locked.stat().st_mode
        self.tp.root.rename(self.tmp / "moved")
        self.link(self.tp.root, outside)
        self.assertEqual(len(isolation.remove_tree(self.tp.workdir)), 1)
        self.assertEqual((locked / "keep.txt").read_text(encoding="utf-8"), "real")
        self.assertEqual(locked.stat().st_mode, mode)

    def test_a_trial_root_swapped_right_before_the_workdir_removal_is_not_followed(self):
        """親を確かめたあと、rmtree の直前に試行ルートを差し替えられても、外の workdir は消さない。"""
        outside, moved, real = self.tmp / "outside", self.tmp / "moved", shutil.rmtree
        (outside / "workdir").mkdir(parents=True)

        def rmtree(*a, **k):
            self.assertIsNotNone(k.get("dir_fd"))
            self.tp.root.rename(moved)
            self.link(self.tp.root, outside)
            return real(*a, **k)

        with mock.patch.object(shutil, "rmtree", rmtree):
            left = isolation.remove_tree(self.tp.workdir)
        self.assertEqual(bool(left), not self.pinned)
        self.assertTrue((outside / "workdir").exists())
        self.assertEqual(moved.exists(), self.pinned)
        self.assertEqual(self.tp.root.is_symlink(), self.pinned)
        self.assertTrue(self.tp.workdir.is_dir())
        self.assertFalse((moved / "workdir").exists())

    def test_a_leftover_without_a_log_argument_goes_to_the_module_logger(self):
        """log を渡さず、認証も複製していないときも、消せなかったことを見えなくしない（PR #45 再設計 r1）。"""
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")), \
                self.assertLogs("harness_eval.isolation", "WARNING") as logs:
            self.assertEqual(isolation.release_home(self.tp), [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("denied", logs.output[0])

    def test_a_credential_moved_out_of_the_home_is_reported(self):
        """複製した認証ファイルだけを一時ホームの外へ移されたら、元の名前に何もないことを報告する。"""
        self.lend()
        stray = self.tp.workdir / "x"
        self.auth.rename(stray)
        self.check_missing()
        self.assertTrue(stray.exists())
        self.check_release()

    def test_workdir_removal_without_rmtree_dir_fd_never_follows_a_swap(self):
        """親の確認後に試行ルートを差し替える。Python 3.10 の rmtree にはパスで渡さない。"""
        outside, moved = self.tmp / "outside", self.tmp / "moved"
        real = outside / "workdir" / "keep.txt"
        real.parent.mkdir(parents=True)
        real.write_text("real", encoding="utf-8")
        (self.tp.workdir / "trial.txt").touch()
        rmtree, stat_at = shutil.rmtree, os.stat

        def swap():
            if not moved.exists():
                self.tp.root.rename(moved)
                self.link(self.tp.root, outside)

        def by_path(path, ignore_errors=False, onerror=None):
            swap()
            return rmtree(path, ignore_errors=ignore_errors)

        def stat_after_swap(path, *a, **k):
            if path == "workdir" and k.get("dir_fd") is not None:
                swap()
            return stat_at(path, *a, **k)

        with mock.patch.object(shutil, "rmtree", by_path), mock.patch.object(os, "stat", stat_after_swap), \
                mock.patch.object(isolation, "sys", version_info=(3, 10), platform=sys.platform):
            left = isolation.remove_tree(self.tp.workdir)
        self.assertEqual(real.read_text(encoding="utf-8"), "real")
        if self.pinned:
            self.assertTrue(moved.exists())
            self.assertFalse((moved / "workdir").exists())
            self.assertEqual(left, [])
        else:
            self.assertTrue(left)
            self.assertTrue((self.tp.workdir / "trial.txt").exists())

    def test_a_credential_moved_by_install_is_reported(self):
        self.lend()
        stray = self.tp.workdir / "moved"
        profile = mock.Mock(install=[{"run": "move"}], base_dir=self.tmp)

        def move(*a, **k):
            self.auth.rename(stray)
            return mock.Mock(returncode=0)

        with mock.patch.object(isolation.subprocess, "run", move):
            isolation.run_install(profile, self.tp, {})
        self.check_missing()
        self.assertEqual(stray.read_text(encoding="utf-8"), "{}")

    def test_a_moved_credential_replaced_by_a_link_or_directory_is_a_failure(self):
        for replacement in ("link", "directory"):
            with self.subTest(replacement=replacement):
                self.tp = isolation.make_trial_paths(self.tmp / replacement, ".claude")
                self.auth = self.tp.config_dir / AUTH
                self.auth.write_text("SECRET", encoding="utf-8")
                self.lend()
                stray = self.auth.rename(self.tp.workdir / "x")
                if replacement == "link":
                    self.auth.symlink_to(stray)
                else:
                    self.auth.mkdir()
                left = isolation.release_home(self.tp, self.logs.append)
                self.assertEqual(stray.read_text(encoding="utf-8"), "SECRET")
                self.assertEqual(len(left), 1)
                self.assertEqual(left[0].step, f"remove {self.auth}")
                self.assertIn("移されて", str(left[0].error))
                self.assertTrue(self.auth.is_symlink() if replacement == "link" else self.auth.is_dir())

    def test_a_credential_removed_by_install_is_reported(self):
        """install が成功しても失敗しても、削除と移動は区別できない。"""
        profile = mock.Mock(install=[{"run": "remove"}], base_dir=self.tmp)
        for code in (0, 3):
            with self.subTest(code=code):
                self.tp = isolation.make_trial_paths(self.tmp / f"install-{code}", ".claude")
                self.auth = self.tp.config_dir / AUTH
                self.auth.write_text("{}", encoding="utf-8")
                self.lend()
                done = mock.Mock(returncode=code, stderr="")
                with mock.patch.object(isolation.subprocess, "run", side_effect=lambda *a, done=done, **k: self.auth.unlink() or done), \
                        mock.patch.object(isolation, "placeholders", return_value={}):
                    if code:
                        with self.assertRaises(RuntimeError):
                            isolation.run_install(profile, self.tp, {})
                    else:
                        isolation.run_install(profile, self.tp, {})
                self.check_missing()

    def test_credentials_are_not_deleted_by_path_first_when_directories_cannot_be_pinned(self):
        """固定できなければ、複製を先に消す操作も木を消す操作も行わない。"""
        self.lend()
        with mock.patch.object(os, "unlink", side_effect=AssertionError("先に消した")) as unlink:
            if self.pinned:
                with isolation._open_tree(self.tp.root) as tree, self.assertRaises(AssertionError):
                    isolation._remove_lent(self.tp, tree, AUTH)
                self.assertIsNotNone(unlink.call_args.kwargs["dir_fd"])
            else:
                with self.assertRaisesRegex(OSError, "dir_fd"), isolation._open_tree(self.tp.root):
                    self.fail("固定できないのに削除に進んだ")
        self.assertEqual(unlink.called, self.pinned)
        self.assertTrue(self.auth.exists())
        self.check_release()

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "権限で参照が失敗しない環境（Windows・root）")
    def test_an_unreadable_home_or_config_dir_is_removed_without_a_failure(self):
        """solver が一時ホーム・設定フォルダそのものの権限をなくしても、直して消せたら失敗にしない（PR #45 レビュー r2）。"""
        for name in ("home", "config_dir"):
            for mode in (0, 0o300, 0o500, 0o600):
                with self.subTest(name=name, mode=oct(mode)):
                    self.tp = isolation.make_trial_paths(self.tmp / f"{name}-{mode}", ".claude")
                    self.auth = self.tp.config_dir / AUTH
                    self.auth.write_text("{}", encoding="utf-8")
                    self.lend()
                    folder = getattr(self.tp, name)
                    folder.chmod(mode)
                    if not self.pinned:
                        self.addCleanup(folder.chmod, 0o700)
                        self.check_unsafe_release()
                        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), mode)
                    else:
                        self.check_release()

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "権限で参照が失敗しない環境（Windows・root）")
    def test_an_inaccessible_trial_root_is_a_failure(self):
        """試行ルートの検索権限がなく、一時ホームの有無を確かめられないときは、消えたと見なさない（PR #45 レビュー r1）。"""
        self.lend()
        self.addCleanup(self.tp.root.chmod, 0o700)
        self.tp.root.chmod(0)
        left = isolation.release_home(self.tp, self.logs.append)
        self.tp.root.chmod(0o700)
        if self.pinned:
            self.assertIsInstance(left[0].error, PermissionError)
        else:
            self.assertEqual(left, [])
            self.assertIn("PermissionError", self.logs[0])
        self.assertTrue(self.auth.exists())

    def test_a_moved_home_or_config_dir_is_a_failure(self):
        """一時ホーム・設定フォルダを別の場所に移されたら（空のフォルダを作り直しても、なくしたままでも）、複製した認証が移動先に
        残りうるので失敗にする（PR #45 レビュー r1）。"""
        for name in ("home", "config_dir"):
            for recreate in (True, False):
                with self.subTest(name=name, recreate=recreate):
                    self.tp = isolation.make_trial_paths(self.tmp / f"{name}-{recreate}", ".claude")
                    self.auth = self.tp.config_dir / AUTH
                    self.auth.write_text("{}", encoding="utf-8")
                    self.lend()
                    d = getattr(self.tp, name)
                    d.rename(self.tp.root / "home2")
                    if recreate:
                        d.mkdir()
                    self.check_unsafe_release()
                    self.assertEqual(len(list((self.tp.root / "home2").rglob(AUTH))), 1)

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
                if not self.pinned:
                    self.addCleanup(x.chmod, 0o700)
        if self.pinned:
            self.check_release()
        else:
            self.check_unsafe_release()
            self.assertIn("PermissionError", self.logs[0])

    def test_very_deep_folders_are_removed(self):
        """再帰の上限・開けるファイルの数・パスの長さの上限より深いフォルダも、失敗にせず消す。"""
        for lent in (True, False):
            with self.subTest(lent=lent):
                self.tp = isolation.make_trial_paths(self.tmp / f"deep-{lent}", ".claude")
                self.auth = self.tp.config_dir / AUTH
                if lent:
                    self.auth.write_text("{}", encoding="utf-8")
                    self.lend()
                self.nest(self.tp.home, self.depth)
                before = fd_count() if POSIX_FD else 0
                with few_files():
                    self.check_release()
                self.assertEqual(fd_count() if POSIX_FD else 0, before)
                self.assertFalse(self.tp.home.exists())

    def nest(self, top: Path, depth: int) -> None:
        if not problems._DIR_FD:
            (top / "/".join("d" * depth)).mkdir(parents=True)
            return
        fd = os.open(top, os.O_RDONLY)
        for _ in range(depth):
            os.mkdir("deep-folder", dir_fd=fd)
            child = os.open("deep-folder", os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = child
        os.close(fd)

    def test_interrupt_while_logging_is_not_swallowed(self):
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")), self.assertRaises(KeyboardInterrupt):
            isolation.release_home(self.tp, mock.Mock(side_effect=KeyboardInterrupt()))

    def test_a_retry_does_not_start_with_leftovers(self):
        (self.tp.workdir / "stale.txt").write_text("x", encoding="utf-8")
        with self.undeletable("stale.txt", PermissionError(errno.EACCES, "denied")):
            if self.pinned:
                with self.assertRaisesRegex(RuntimeError, "stale.txt"):
                    isolation.make_trial_paths(self.tp.root, ".claude")
            else:
                retry = isolation.make_trial_paths(self.tp.root, ".claude", expected=self.tp.created[self.tp.root], log=self.logs.append)
                self.assertNotEqual(retry.root, self.tp.root)
                self.assertEqual(list(retry.workdir.iterdir()), [])
                self.assertIn("stale.txt", self.logs[0])
        self.assertTrue((self.tp.workdir / "stale.txt").exists())

    @unittest.skipIf(os.name == "nt", "POSIX の権限")
    def test_permissions_outside_the_tree_are_not_changed(self):
        outside = self.tmp / "outside"
        outside.mkdir(mode=0o500)
        (self.tp.home / "link").symlink_to(outside, target_is_directory=True)
        with self.undeletable("other.txt", PermissionError(errno.EACCES, "denied")):
            isolation.release_home(self.tp, self.logs.append)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o500)

    def test_clear_path_does_not_follow_a_replaced_parent(self):
        outside = self.external()
        self.tp.config_dir.rename(self.tmp / "moved")
        self.link(self.tp.config_dir, outside / "home" / ".claude")
        with self.assertRaises(OSError):
            isolation.clear_path(self.auth)
        self.assert_untouched(outside)

    def test_clear_path_removes_a_directory_only_when_pinned(self):
        if self.pinned:
            isolation.clear_path(self.tp.config_dir)
            self.assertFalse(self.tp.config_dir.exists())
        else:
            with self.assertRaisesRegex(OSError, "dir_fd"):
                isolation.clear_path(self.tp.config_dir)
            self.assertTrue(self.auth.exists())

    def test_discard_home_warns_instead_of_raising(self):
        """判定・harvest・改善役は、費用を確定する前なので例外にせず、認証が残りうることを知らせる。"""
        self.lend()
        with self.undeletable(AUTH, PermissionError(errno.EACCES, "denied")):
            isolation.discard_home(self.tp, self.logs.append)
        self.assertEqual(len(self.logs), 1)
        self.assertIn("認証ファイルが残っている可能性", self.logs[0])


class RemoveTreeByPath(RemoveTree):
    """dir_fd がない環境（Windows など）では作成時の記録と照合して消す。"""
    pinned = False
    depth = 50

    def test_no_path_mutation_without_dir_fd_or_recorded_identity(self):
        self.lend()
        self.tp.created.clear()
        deny = mock.Mock(side_effect=AssertionError("パスで削除・改名・権限変更した"))
        with mock.patch.multiple(os, rename=deny, unlink=deny, rmdir=deny, chmod=deny), mock.patch.object(shutil, "rmtree", deny):
            for path in (self.auth, self.tp.home):
                with self.assertRaisesRegex(OSError, "dir_fd"):
                    isolation.clear_path(path)
            self.assertTrue(isolation.remove_tree(self.tp.workdir))
            isolation.discard_home(self.tp, self.logs.append)
        deny.assert_not_called()
        self.assertIn("dir_fd", self.logs[0])
        self.assertTrue(self.auth.exists() and self.tp.workdir.exists() and self.tp.tmp.exists())

    def test_the_real_file_survives_a_second_swap_or_an_interrupt(self):
        """消す直前に設定フォルダを本物へのリンクに差し替え、そのあとリンクを外す・元に戻す・中断しても、本物は本物のフォルダに残る
        （試行ルートごと消す discard_home でも。PR #45 再設計 r1）。"""
        for then in ("unlink", "swap back", "interrupt"):
            with self.subTest(then=then):
                self.logs.clear()
                self.tp = isolation.make_trial_paths(self.tmp / f"trial-{then}", ".claude")
                self.auth = self.tp.config_dir / AUTH
                self.auth.write_text("{}", encoding="utf-8")
                self.lend()
                self.discard_with_second_swap(then)

    def discard_with_second_swap(self, then: str) -> None:
        real_dir, moved, config_dir = self.tmp / f"real {then}", self.tmp / f"moved {then}", self.tp.config_dir
        real_dir.mkdir()
        (real_dir / AUTH).write_text("real", encoding="utf-8")
        rename, lstat, stop = os.rename, os.lstat, []

        def swapping(src, dst):
            if Path(src).name != AUTH or moved.exists():
                return rename(src, dst)
            rename(config_dir, moved)
            self.link(config_dir, real_dir)
            rename(src, dst)
            if then == "interrupt":
                stop.append(True)
                return
            os.rmdir(config_dir) if os.name == "nt" else os.unlink(config_dir)
            if then == "swap back":
                rename(moved, config_dir)
                moved.mkdir()

        def interrupting(path, *a, **k):
            if stop:
                stop.clear()
                raise KeyboardInterrupt
            return lstat(path, *a, **k)

        with mock.patch.multiple(os, rename=swapping, lstat=interrupting):
            isolation.discard_home(self.tp, self.logs.append)
        self.assertEqual(self.logs, [])
        self.assertEqual((real_dir / AUTH).read_text(encoding="utf-8"), "real")
        self.assertFalse(moved.exists())
        self.assertFalse(self.tp.root.exists())
        self.assertEqual([f.read_text(encoding="utf-8") for f in real_dir.iterdir()], ["real"])


class RunnerReportsLeftovers(unittest.TestCase):
    def test_keep_none_does_not_follow_a_replaced_parent_of_the_trial_root(self):
        tmp = Path(tempfile.mkdtemp(prefix="he parent "))
        self.addCleanup(shutil.rmtree, tmp, True)
        logs = []
        r = runner.Runner(load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")]), [load_profile(profile_file(tmp))],
                          runner.RunOptions(llm=False, use_cache=False, keep="none", log=logs.append), tmp / "out")
        outside = tmp / "outside"
        keep = outside / "0" / "workdir" / "keep.txt"
        keep.parent.mkdir(parents=True)
        keep.write_text("real", encoding="utf-8")

        def execute_in(task, profile, trial, key, adapter, tdir, tp):
            tp.root.parent.rename(tmp / "moved")
            tp.root.parent.symlink_to(outside, target_is_directory=True)
            return r._record(task, profile, trial, key, trial_dir=str(tdir), passed=True)

        with mock.patch.object(r, "_execute_in", execute_in):
            rec = r._one(*r.pairs[0], 0, lambda rec: None)
        self.assertEqual(keep.read_text(encoding="utf-8"), "real")
        self.assertTrue(any(f"remove {Path(rec.trial_dir) / 'workdir'}" in line for line in logs), logs)

    def run_one(self, lent: bool):
        """認証の複製を消せない試行を _one で走らせる。戻り値: (出た例外, 記録, ログ, 確定した費用)。"""
        tmp = Path(tempfile.mkdtemp(prefix="he leftover "))
        self.addCleanup(shutil.rmtree, tmp, True)
        logs, records = [], []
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

        raised = None
        denied = mock.Mock(side_effect=PermissionError(errno.EACCES, "denied"))
        with mock.patch.object(r, "_execute_in", execute_in), before_deleting(AUTH, denied):
            try:
                r._one(task, profile, 0, records.append)
            except OSError as e:
                raised = e
        return raised, records, logs, r.spent

    def test_leftover_credentials_stop_the_run_after_accounting(self):
        raised, records, logs, spent = self.run_one(lent=True)
        if isolation._DIR_FD:
            self.assertIsInstance(raised, PermissionError)
            self.assertTrue(any(AUTH in x for x in logs), logs)
        else:
            self.assertIsNone(raised)
            self.assertTrue(any(AUTH in x and "denied" in x for x in logs), logs)
        self.assertEqual((len(records), spent), (1, 1.25))

    def test_no_dir_fd_reports_home_and_workdir_after_accounting(self):
        with mock.patch.object(isolation, "_DIR_FD", False):
            raised, records, logs, spent = self.run_one(lent=True)
        self.assertIsNone(raised)
        self.assertEqual((len(records), spent), (1, 1.25))
        root = Path(records[0].trial_dir)
        self.assertTrue((root / "home" / ".claude" / AUTH).exists())
        self.assertFalse((root / "workdir").exists())
        self.assertTrue(any(str(root / "home") in line and "denied" in line for line in logs), logs)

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


class WindowsDirGuard(unittest.TestCase):
    """Windows の _guard_dir が共有判定に入るアクセスで FILE_SHARE_DELETE を拒否し、rmdir 前に閉じることを確かめる。"""

    _SHARE_CHECKED_ACCESS = 0x00000001 | 0x00000002 | 0x00000004 | 0x00000020 | 0x00010000
    _FILE_SHARE_DELETE = 0x00000004
    _REQUIRED_FLAGS = 0x02000000 | 0x00200000

    def _fake_win_env(self):
        calls: list[tuple[str, int, int, int]] = []
        opened: dict[int, tuple[Path, int, int]] = {}
        next_handle = [0]

        class FakeWinapi:
            OPEN_EXISTING = 3

            @staticmethod
            def CreateFile(name, access, share, sec, disp, flags, tmpl):
                next_handle[0] += 1
                h = next_handle[0]
                calls.append((name, access, share, flags))
                opened[h] = (Path(name).absolute(), access, share)
                return h

            @staticmethod
            def CloseHandle(h):
                opened.pop(h)

        def blocks_delete(target: Path, *, include_descendants: bool) -> bool:
            target = target.absolute()
            for p, access, share in opened.values():
                if not (access & self._SHARE_CHECKED_ACCESS) or (share & self._FILE_SHARE_DELETE):
                    continue
                if p == target or (include_descendants and target in p.parents):
                    return True
            return False

        real_rename, real_rmdir = os.rename, os.rmdir

        def nt_rename(src, dst, *a, **k):
            if blocks_delete(Path(os.fsdecode(src)), include_descendants=True):
                raise PermissionError(errno.EACCES, "sharing violation", os.fsdecode(src))
            return real_rename(src, dst, *a, **k)

        def nt_rmdir(target, *a, **k):
            if blocks_delete(Path(os.fsdecode(target)), include_descendants=True):
                raise PermissionError(errno.EACCES, "sharing violation", os.fsdecode(target))
            return real_rmdir(target, *a, **k)

        class FakeNtOs:
            name = "nt"
            rmdir = staticmethod(nt_rmdir)

            def __getattr__(self, item):
                return getattr(os, item)

        return FakeWinapi(), FakeNtOs(), nt_rename, calls, opened

    def test_guard_opens_with_share_checked_access_and_closes_on_error(self):
        tmp = Path(tempfile.mkdtemp(prefix="he winguard "))
        self.addCleanup(shutil.rmtree, tmp, True)
        target = tmp / "dir"
        target.mkdir()
        st = os.lstat(target)
        fake_winapi, fake_nt_os, _, calls, opened = self._fake_win_env()

        with mock.patch.dict(sys.modules, {"_winapi": fake_winapi}), mock.patch.object(isolation, "os", fake_nt_os):
            with isolation._guard_dir(target, (st.st_dev, st.st_ino)) as guarded:
                self.assertEqual(guarded, target)
                self.assertEqual(len(opened), 1)
            self.assertEqual(opened, {})
            with self.assertRaises(OSError):
                with isolation._guard_dir(target, (st.st_dev, st.st_ino + 1)):
                    self.fail("別のフォルダを受け入れた")
            self.assertEqual(opened, {})

        self.assertEqual(len(calls), 2)
        for _, access, share, flags in calls:
            self.assertTrue(access & self._SHARE_CHECKED_ACCESS, f"共有判定に入らないアクセス: {access:#x}")
            self.assertFalse(share & self._FILE_SHARE_DELETE, f"FILE_SHARE_DELETE を許している: {share:#x}")
            self.assertEqual(flags & self._REQUIRED_FLAGS, self._REQUIRED_FLAGS)

    def test_guard_blocks_config_dir_rename_before_unlink_and_allows_own_rmdir(self):
        tmp = Path(tempfile.mkdtemp(prefix="he winguard swap "))
        self.addCleanup(shutil.rmtree, tmp, True)
        tp = isolation.make_trial_paths(tmp / "t", ".claude")
        auth = tp.config_dir / AUTH
        auth.write_text("{}", encoding="utf-8")
        tp.lent.append(Lent("claude_code", tmp / "src", auth, ""))
        outside = tmp / "outside"
        (outside / "home" / ".claude").mkdir(parents=True)
        (outside / "home" / ".claude" / AUTH).write_text("real", encoding="utf-8")
        moved = tmp / "moved"
        fake_winapi, fake_nt_os, nt_rename, _, opened = self._fake_win_env()
        blocked: list[bool] = []
        logs: list[str] = []

        def swap():
            try:
                nt_rename(tp.config_dir, moved)
            except PermissionError:
                blocked.append(True)
                return
            tp.config_dir.symlink_to(outside / "home" / ".claude", target_is_directory=True)

        with mock.patch.dict(sys.modules, {"_winapi": fake_winapi}), \
                mock.patch.object(isolation, "_DIR_FD", False), \
                mock.patch.object(isolation, "os", fake_nt_os), \
                before_deleting(AUTH, swap):
            left = isolation.release_home(tp, logs.append)

        self.assertEqual(blocked, [True])
        self.assertFalse(moved.exists())
        self.assertEqual((outside / "home" / ".claude" / AUTH).read_text(encoding="utf-8"), "real")
        self.assertEqual(left, [])
        self.assertEqual(logs, [])
        self.assertFalse(tp.home.exists() or tp.tmp.exists())
        self.assertEqual(opened, {})


class MacOSPathAliases(unittest.TestCase):
    """macOS の OS 標準 symlink（/var・/tmp・/etc -> /private/...）と、/proc/self/fd のない環境・フォールバックの回帰テスト。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="he macos ")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.aliases: dict[Path, Path] = {}
        for name in ("var", "tmp", "etc"):
            real = self.root / "private" / name
            real.mkdir(parents=True)
            link = self.root / name
            link.symlink_to(Path("private") / name, target_is_directory=True)
            self.aliases[link] = real

    def _no_proc_fd(self):
        real_stat = os.stat

        def stat_without_proc_fd(path, *a, **k):
            if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path).startswith("/proc/self/fd"):
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", os.fsdecode(path))
            return real_stat(path, *a, **k)

        return mock.patch.object(os, "stat", stat_without_proc_fd)

    def _fake_posix_os(self):
        opened: dict[int, Path] = {}
        next_fd = [100]
        on_unlink: list[Callable[[], object]] = []
        real_lstat, real_stat = os.lstat, os.stat
        real_listdir, real_unlink, real_rmdir, real_rename = os.listdir, os.unlink, os.rmdir, os.rename

        def track_rename(src: Path, dst: Path) -> None:
            src_abs, dst_abs = src.absolute(), dst.absolute()
            real_rename(src_abs, dst_abs)
            for fd, p in list(opened.items()):
                if p == src_abs:
                    opened[fd] = dst_abs
                elif src_abs in p.parents:
                    opened[fd] = dst_abs / p.relative_to(src_abs)

        class FakePosixOs:
            name = "posix"

            @staticmethod
            def open(path, flags, *a, dir_fd=None, **k):
                target = (opened[dir_fd] / path) if dir_fd is not None else Path(path)
                st = real_lstat(target)
                if isolation._is_link(st):
                    raise OSError(errno.ELOOP, "link", str(target))
                if not stat.S_ISDIR(st.st_mode):
                    raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(target))
                next_fd[0] += 1
                fd = next_fd[0]
                opened[fd] = target.absolute()
                return fd

            @staticmethod
            def fstat(fd):
                return real_lstat(opened[fd])

            @staticmethod
            def close(fd):
                opened.pop(fd)

            @staticmethod
            def listdir(path="."):
                return real_listdir(opened[path] if isinstance(path, int) else path)

            @staticmethod
            def stat(path, *a, dir_fd=None, follow_symlinks=True, **k):
                if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path).replace("\\", "/").startswith("/proc/self/fd"):
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", os.fsdecode(path))
                target = (opened[dir_fd] / path) if dir_fd is not None else path
                return real_lstat(target) if not follow_symlinks else real_stat(target, *a, **k)

            @staticmethod
            def unlink(path, *, dir_fd=None):
                if Path(os.fsdecode(path)).name == AUTH and on_unlink:
                    on_unlink[0]()
                target = (opened[dir_fd] / path) if dir_fd is not None else path
                return real_unlink(target)

            @staticmethod
            def rmdir(path, *, dir_fd=None):
                target = (opened[dir_fd] / path) if dir_fd is not None else path
                return real_rmdir(target)

            def __getattr__(self, item):
                return getattr(os, item)

        return FakePosixOs(), opened, on_unlink, track_rename

    def test_macos_standard_symlinks_allow_initial_creation_and_safe_removal(self):
        """macOS の /var・/tmp・/etc 下（直下と深い階層の両方）で初回作成と安全な削除ができる。"""
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", self.aliases):
            for pinned in ({False, isolation._DIR_FD}):
                with mock.patch.object(isolation, "_DIR_FD", pinned):
                    targets = [
                        self.root / "var" / "folders" / f"p{int(pinned)}" / "t",
                        self.root / "tmp" / f"t-{int(pinned)}",
                        self.root / "etc" / f"sub-{int(pinned)}" / "t",
                    ]
                    for target in targets:
                        with self.subTest(pinned=pinned, target=target):
                            logs: list[str] = []
                            tp = isolation.make_trial_paths(target, ".claude", log=logs.append)
                            self.assertEqual(tp.root, target)
                            self.assertEqual(logs, [])
                            auth = tp.config_dir / AUTH
                            auth.write_text("{}", encoding="utf-8")
                            tp.lent.append(Lent("claude_code", self.root / "src", auth, ""))
                            self.assertEqual(isolation.release_home(tp, logs.append), [])
                            self.assertEqual(logs, [])
                            self.assertFalse(tp.home.exists() or tp.tmp.exists())
                            self.assertEqual(isolation.remove_tree(tp.root, tp.created[tp.root]), [])
                            self.assertFalse(tp.root.exists())

    def test_standard_symlink_allowance_is_macos_only_and_verifies_target_and_ancestors(self):
        """macOS 以外・期待外のリンク先・実体途中のリンク・利用者リンクは引き続き拒否し、外部を消さない。"""
        outside = self.root / "outside"
        (outside / "t" / "keep").mkdir(parents=True)
        (outside / "t" / "keep" / "f.txt").write_text("real", encoding="utf-8")
        safe_tmp = self.root / "safe_tmp"
        safe_tmp.mkdir()

        # 1. macOS 以外では標準リンク名でも拒否し、リンク先には書かずに確認済みの一時フォルダへ逃がす
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", self.aliases), \
                mock.patch.object(isolation, "_DIR_FD", False), \
                mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(safe_tmp)):
            with self.assertRaises(OSError):
                isolation._check_path(self.root / "var")
            self.assertTrue(isolation.remove_tree(self.root / "var" / "folders" / "t"))
            logs: list[str] = []
            tp = isolation.make_trial_paths(self.root / "var" / "folders" / "t", ".claude", log=logs.append)
            self.assertEqual(tp.root.parent, safe_tmp)
            self.assertTrue(logs)
            self.assertFalse((self.root / "private" / "var" / "folders").exists())
            isolation._check_path(tp.root)

        # 2. macOS でもリンク先が期待と違えば拒否し、外部を消さない
        bad_root = self.root / "bad-target"
        bad_root.mkdir()
        (bad_root / "var").symlink_to(outside, target_is_directory=True)
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", {bad_root / "var": bad_root / "private" / "var"}), \
                mock.patch.object(isolation, "_DIR_FD", False):
            with self.assertRaises(OSError):
                isolation._check_path(bad_root / "var")
            self.assertTrue(isolation.remove_tree(bad_root / "var" / "t"))
            self.assertEqual((outside / "t" / "keep" / "f.txt").read_text(encoding="utf-8"), "real")

        # 3. リンク先の名目上は /private/var でも、実体自体がリンクなら拒否する
        chained = self.root / "chained"
        (chained / "private").mkdir(parents=True)
        (chained / "private" / "var").symlink_to(outside, target_is_directory=True)
        (chained / "var").symlink_to(Path("private") / "var", target_is_directory=True)
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", {chained / "var": chained / "private" / "var"}), \
                mock.patch.object(isolation, "_DIR_FD", False):
            with self.assertRaises(OSError):
                isolation._check_path(chained / "var")
            self.assertTrue(isolation.remove_tree(chained / "var" / "t"))
            self.assertEqual((outside / "t" / "keep" / "f.txt").read_text(encoding="utf-8"), "real")

        # 4. 正規の /var の下に利用者が作った親 symlink は引き続き拒否し、外部を消さずリンク先にも書かずに続行する
        user_link = self.root / "var" / "user_link"
        user_link.symlink_to(outside, target_is_directory=True)
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", self.aliases), \
                mock.patch.object(isolation, "_DIR_FD", False), \
                mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(safe_tmp)):
            with self.assertRaises(OSError):
                isolation._check_path(user_link)
            self.assertTrue(isolation.remove_tree(user_link / "t"))
            logs4: list[str] = []
            tp4 = isolation.make_trial_paths(user_link / "t", ".claude", log=logs4.append)
            self.assertEqual(tp4.root.parent, safe_tmp)
            self.assertTrue(logs4)
            self.assertEqual((outside / "t" / "keep" / "f.txt").read_text(encoding="utf-8"), "real")
            self.assertEqual(list((self.root / "var").glob("trial-*")), [])
            self.assertEqual(list(outside.glob("trial-*")), [])

    def test_fallback_uses_verified_writable_location_and_stops_only_when_none_available(self):
        """親にリンクがあってもリンク先へ書かず安全な一時フォルダへ逃がし、安全なルート直下はその直下を使い、安全な場所が無いときだけ止める。"""
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("real", encoding="utf-8")
        link_parent = self.root / "link_parent"
        link_parent.symlink_to(outside, target_is_directory=True)
        safe_tmp = self.root / "safe_tmp"
        safe_tmp.mkdir()
        fs_root = Path(self.root.anchor)
        fs_root_child = fs_root / "he-root-trial"
        denied = [isolation.Failure(f"remove {fs_root_child}", PermissionError(errno.EACCES, "denied"))]
        real_mkdtemp = tempfile.mkdtemp

        with mock.patch.object(isolation, "_DIR_FD", False):
            # (a) 親やその上に symlink があるときはリンク先に書かず、確認済みの一時フォルダへ警告付きで逃がす
            with mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(safe_tmp)):
                for target in (link_parent / "t", link_parent / "sub" / "t"):
                    with self.subTest(case="symlink_parent", target=target):
                        logs: list[str] = []
                        tp = isolation.make_trial_paths(target, ".claude", log=logs.append)
                        self.assertEqual(tp.root.parent, safe_tmp)
                        self.assertTrue(logs)
                        isolation._check_path(tp.root)
                        self.assertEqual(isolation.release_home(tp), [])
                        self.assertEqual(isolation.remove_tree(tp.root, tp.created[tp.root]), [])

            # (b1) ルート直下（例: D:\t）でも親が安全で書き込めるなら、その直下に作る
            fake_drive = self.root / "fake_drive"
            fake_drive.mkdir()
            tried_writable: list[Path] = []

            def writable_root_mkdtemp(*, prefix="tmp", dir=None):
                tried_writable.append(Path(dir))
                return real_mkdtemp(prefix=prefix, dir=fake_drive if Path(dir) == fs_root else dir)

            with mock.patch.object(isolation, "remove_tree", return_value=denied), \
                    mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(safe_tmp)), \
                    mock.patch.object(isolation.tempfile, "mkdtemp", side_effect=writable_root_mkdtemp):
                logs = []
                tp = isolation.make_trial_paths(fs_root_child, ".claude", log=logs.append)
                self.assertEqual(tried_writable, [fs_root])
                self.assertEqual(tp.root.parent, fake_drive)
                self.assertTrue(logs)

            # (b2) ルート直下が書き込めないなら確認済みの一時フォルダへ逃がす
            tried_readonly: list[Path] = []

            def readonly_root_mkdtemp(*, prefix="tmp", dir=None):
                tried_readonly.append(Path(dir))
                if Path(dir) == fs_root:
                    raise PermissionError(errno.EACCES, "read-only root")
                return real_mkdtemp(prefix=prefix, dir=dir)

            with mock.patch.object(isolation, "remove_tree", return_value=denied), \
                    mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(safe_tmp)), \
                    mock.patch.object(isolation.tempfile, "mkdtemp", side_effect=readonly_root_mkdtemp):
                logs = []
                tp = isolation.make_trial_paths(fs_root_child, ".claude", log=logs.append)
                self.assertEqual(tried_readonly, [fs_root, safe_tmp])
                self.assertEqual(tp.root.parent, safe_tmp)
                self.assertTrue(logs)

            # (c) 安全に書き込める場所が一つもないときだけ RuntimeError で止める（リンク先には書かない）
            with mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(link_parent)), \
                    mock.patch.object(isolation.tempfile, "mkdtemp", side_effect=AssertionError("リンク先に代替フォルダを作った")):
                logs = []
                with self.assertRaises(RuntimeError):
                    isolation.make_trial_paths(link_parent / "t", ".claude", log=logs.append)
                self.assertEqual(logs, [])

            with mock.patch.object(isolation.tempfile, "gettempdir", return_value=str(safe_tmp)), \
                    mock.patch.object(isolation.tempfile, "mkdtemp", side_effect=PermissionError(errno.EACCES, "denied")):
                logs = []
                with self.assertRaises(RuntimeError):
                    isolation.make_trial_paths(link_parent / "t", ".claude", log=logs.append)
                self.assertEqual(logs, [])

        self.assertEqual(list(self.root.glob("trial-*")), [])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["keep.txt"])
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "real")

    def test_posix_without_proc_self_fd_removes_safely_and_fails_closed_without_fd_ops(self):
        """/proc/self/fd がない POSIX（macOS 相当）でも _DIR_FD=False で安全に削除でき、fd 操作も無ければ fail-closed。"""
        modes = (False, True) if os.name != "nt" and isolation._FD_OPS else (True,)
        for simulated in modes:
            with self.subTest(simulated=simulated):
                tag = "sim" if simulated else "real"
                opened = None
                with ExitStack() as stack:
                    stack.enter_context(mock.patch.object(sys, "platform", "darwin"))
                    stack.enter_context(mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", self.aliases))
                    stack.enter_context(mock.patch.object(isolation, "_DIR_FD", False))
                    if simulated:
                        fake_os, opened, on_unlink, track_rename = self._fake_posix_os()
                        stack.enter_context(mock.patch.object(isolation, "os", fake_os))
                        stack.enter_context(mock.patch.object(isolation, "_FD_OPS", True))
                    else:
                        stack.enter_context(self._no_proc_fd())

                    target = self.root / "var" / "folders" / f"noproc-{tag}" / "t"
                    tp = isolation.make_trial_paths(target, ".claude")
                    auth = tp.config_dir / AUTH
                    auth.write_text("{}", encoding="utf-8")
                    (tp.workdir / "w.txt").write_text("w", encoding="utf-8")
                    outside = self.root / f"outside-noproc-{tag}"
                    (outside / "home" / ".claude").mkdir(parents=True)
                    (outside / "home" / ".claude" / AUTH).write_text("real", encoding="utf-8")
                    moved = self.root / f"moved-noproc-{tag}"

                    rename_fn = track_rename if simulated else Path.rename

                    def swap(tp=tp, moved=moved, outside=outside, rename_fn=rename_fn):
                        if not moved.exists():
                            rename_fn(tp.config_dir, moved)
                            tp.config_dir.symlink_to(outside / "home" / ".claude", target_is_directory=True)

                    tp.lent.append(Lent("claude_code", self.root / "src", auth, ""))
                    logs: list[str] = []
                    if simulated:
                        on_unlink.append(swap)
                        try:
                            left = isolation.release_home(tp, logs.append)
                        finally:
                            on_unlink.clear()
                    else:
                        with before_deleting(AUTH, swap):
                            left = isolation.release_home(tp, logs.append)
                    self.assertEqual(left, [])
                    self.assertTrue(moved.exists())
                    self.assertFalse((moved / AUTH).exists())
                    self.assertEqual((outside / "home" / ".claude" / AUTH).read_text(encoding="utf-8"), "real")
                    self.assertEqual(isolation.remove_tree(tp.workdir, expected_parent=tp.created[tp.root]), [])
                    self.assertFalse(tp.workdir.exists())
                    if opened is not None:
                        self.assertEqual(opened, {})

                    # /proc/self/fd も fd 相対操作も使えないときは FileNotFoundError を「削除済み」と誤認せず fail-closed で残す
                    tp2 = isolation.make_trial_paths(self.root / "var" / "folders" / f"nofdops-{tag}" / "t", ".claude")
                    (tp2.workdir / "keep.txt").write_text("k", encoding="utf-8")
                    logs2: list[str] = []
                    with mock.patch.object(isolation, "_FD_OPS", False):
                        wd_left = isolation.remove_tree(tp2.workdir, expected_parent=tp2.created[tp2.root])
                        isolation.release_home(tp2, logs2.append)
                    self.assertEqual(len(wd_left), 1)
                    self.assertEqual(wd_left[0].error.errno, errno.ENOSYS)
                    self.assertTrue((tp2.workdir / "keep.txt").exists())
                    self.assertTrue(tp2.home.exists())
                    self.assertTrue(logs2)
                    if opened is not None:
                        self.assertEqual(opened, {})

    def test_windows_dir_guard_under_macos_standard_symlink(self):
        """macOS の /var symlink 配下で WindowsDirGuard 相当の模擬実行をしても成功する。"""
        helper = WindowsDirGuard()
        fake_winapi, fake_nt_os, nt_rename, _, opened = helper._fake_win_env()
        outside = self.root / "outside-win"
        (outside / "home" / ".claude").mkdir(parents=True)
        (outside / "home" / ".claude" / AUTH).write_text("real", encoding="utf-8")
        moved = self.root / "moved-win"
        blocked: list[bool] = []
        logs: list[str] = []

        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(isolation, "_MACOS_SYSTEM_LINKS", self.aliases):
            tp = isolation.make_trial_paths(self.root / "var" / "folders" / "winguard" / "t", ".claude")
            auth = tp.config_dir / AUTH
            auth.write_text("{}", encoding="utf-8")
            tp.lent.append(Lent("claude_code", self.root / "src", auth, ""))

            def swap():
                try:
                    nt_rename(tp.config_dir, moved)
                except PermissionError:
                    blocked.append(True)
                    return
                tp.config_dir.symlink_to(outside / "home" / ".claude", target_is_directory=True)

            with mock.patch.dict(sys.modules, {"_winapi": fake_winapi}), \
                    mock.patch.object(isolation, "_DIR_FD", False), \
                    mock.patch.object(isolation, "os", fake_nt_os), \
                    before_deleting(AUTH, swap):
                left = isolation.release_home(tp, logs.append)

        self.assertEqual(blocked, [True])
        self.assertFalse(moved.exists())
        self.assertEqual((outside / "home" / ".claude" / AUTH).read_text(encoding="utf-8"), "real")
        self.assertEqual(left, [])
        self.assertEqual(logs, [])
        self.assertFalse(tp.home.exists() or tp.tmp.exists())
        self.assertEqual(opened, {})


if __name__ == "__main__":
    unittest.main()
