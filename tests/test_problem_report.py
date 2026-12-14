"""problem_report（プロファイル、既定 off）のテスト。偽の CLI だけを使う（モデルは呼ばない）。
- off: 環境変数もプロンプトの案内もなく、記録・成果物は以前と同じ
- on: solver の起動前に固定したフォルダの報告を、一時ホームを消す前に集め、伏せて、起動前に固定した試行ルートの problems.jsonl に
  残す（壊れた行・多すぎる・大きすぎる・リンク・差し替え・FIFO を扱う。試行ルートを差し替えられてもその先には書かない）
- meta.problems・HTML の「問題の報告」には件数と種類だけ。報告の書き込みのコマンドの本文（秘密を含む）は tool_calls（trials.jsonl・
  キャッシュ）に伏せずに残る
- 報告の書き込み（偽 CLI が本物と同じ形のツールイベントとして出す）は通常のツール呼び出し: tool_calls・過程の採点・漏洩検査に入る
  （validate・run が警告する）。報告の中身（ファイルだけの報告）は採点・除外・結論・gate を変えない
- 伏せる値は長さにかかわらず伏せる（短い値は単語・値として丸ごと現れたときだけ。off の場合を含む）。profile.env の置き換えたあとの値も伏せる
- 報告先を用意できないとき（install が同名のファイルを置いた・未対応の環境・複製した認証ファイルを読めない・消えた）は、その試行の
  報告だけを無効にする（--add-dir も足さない）
- Codex の workspace-write では --add-dir で報告先を足し、利用者の -c・--config（どの書き方でも）には触れない
- 隔離（bwrap）の中から書け、試行ルートには書けない"""
import contextlib
import dataclasses
import errno
import hashlib
import io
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
sys.path.insert(0, str(ROOT / "tests"))

from harness_eval import credentials, problems, report, runner  # noqa: E402
from harness_eval.adapters import ClaudeAdapter, CodexAdapter  # noqa: E402
from harness_eval.cheatproof import leak_check  # noqa: E402
from harness_eval.cli import main  # noqa: E402
from harness_eval.isolation import bwrap_problem  # noqa: E402
from harness_eval.record import TrialRecord  # noqa: E402
from harness_eval.spec import OPT_IN_KEYS, PROCESS_GRADERS, SpecError, lint, load_profile, load_task, load_tasks  # noqa: E402
from fake_env import FAKE_VARS, SUFFIX  # noqa: E402
from fake_agents.fake_report import FLAG_SECRET, SECRET, SHORT_SECRET  # noqa: E402

FAKE = ROOT / "tests" / "fake_agents"
PY = sys.executable
EX = ROOT / "examples"
GOLDEN = {"claude-baseline": "f13dc562215a72b8", "codex-baseline": "1ac4e0b532aa70a2"}  # 変更前のコードで計算した値
# 採点・除外・結論に関わる記録の項目（報告の中身だけで変わってはいけないもの）
GRADING = ("grader_results", "score", "passed", "cmp_score", "cmp_passed", "valid", "invalid_reason", "error", "failure_tags",
           "tool_calls", "files_created", "files_modified", "final_message")
POSIX_FD = problems._DIR_FD and os.name != "nt"
# Bash を一度も使わないことと、ツールを 1 回も使わないことが合格条件のタスク（報告の書き込みも数える）
NO_TOOLS_TASK = """id: report-no-tools
targets: [claude_code, codex]
tags: [smoke]
prompt: |
  17 × 23 はいくつですか。数字だけ答えてください。
limits: {max_turns: 3, timeout_s: 120}
graders:
  - {type: regex, pattern: '\\b391\\b'}
  - {type: tool_used, tool: 'Bash|shell', max: 0}
  - {type: tool_used, tool: '.*', max: 0}
"""


class FailingOs:
    """problems の中の os だけを差し替える（ほかの属性は本物）。call（open・read・fstat・stat）が報告ファイル（open・stat は名前、
    read・fstat は開いた報告ファイルの fd）に対して呼ばれたら OSError(code) を出す。ハーネス側の一時的な I/O の失敗の注入用。"""

    def __init__(self, call: str, code: int):
        self.call, self.code, self._fds = call, code, set()

    def __getattr__(self, name: str):
        return getattr(os, name)

    def _fail(self, name: str, target) -> None:
        if name == self.call and (target == problems.FILENAME or target in self._fds):
            raise OSError(self.code, os.strerror(self.code))

    def open(self, path, *a, **k):
        self._fail("open", path)
        fd = os.open(path, *a, **k)
        if path == problems.FILENAME:
            self._fds.add(fd)
        return fd

    def stat(self, path, *a, **k):
        self._fail("stat", path)
        return os.stat(path, *a, **k)

    def fstat(self, fd):
        self._fail("fstat", fd)
        return os.fstat(fd)

    def read(self, fd, n):
        self._fail("read", fd)
        return os.read(fd, n)

    def close(self, fd):
        self._fds.discard(fd)
        return os.close(fd)


IO_FAILURES = (("open", errno.EMFILE), ("open", errno.ENFILE), ("read", errno.EIO), ("fstat", errno.EIO),
               ("stat", errno.ENOMEM), ("read", errno.EAGAIN))


class CloseEIO:
    """problems の中の os だけを差し替える（ほかの属性は本物）。close で fd を閉じたあと EIO を出す（Linux と同じく、close が失敗しても
    fd は解放される）。fail が None なら最初の 1 回だけ、集合なら、その中の fd のときだけ失敗する。"""

    def __init__(self, fail: set | None = None):
        self.fail, self.calls = fail, []

    def __getattr__(self, name: str):
        return getattr(os, name)

    def close(self, fd):
        self.calls.append(fd)
        os.close(fd)
        if (len(self.calls) == 1) if self.fail is None else (fd in self.fail):
            raise OSError(errno.EIO, os.strerror(errno.EIO))


def fd_count() -> int:
    return len(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))


def legacy_key(task, profile, version, trial, opt, route="", *, routes=None) -> str:
    """c30bbb7 までの cache_key（報告の読み取りの版を入れない）。以前の版が保存したキャッシュの再現用。"""
    route = routes if routes is not None else route
    raw = "|".join([runner.CACHE_SCHEMA, runner.__version__, task.id, task.content_hash(), profile.id, profile.content_hash(),
                    str(version), str(trial), route, "llm" if opt.llm else "no-llm"])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


FLAGS = {"off": {}, "limits": {"show_limits": True}, "report": {"problem_report": True},
         "both": {"show_limits": True, "problem_report": True}}


def stat_mode(p: Path) -> int:
    return os.stat(p).st_mode & 0o777


def run_cli(*args: str) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = main(list(args))
    return code, buf.getvalue()


@unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境（報告は無効になる。Unsupported の試験で確認）")
class Collect(unittest.TestCase):
    """problems.open_channel・collect の単体テスト（solver の起動前に固定したフォルダの報告を、ホストが読むところ）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report unit "))
        self.trial = self.tmp / "trial"
        self.home = self.trial / "home"
        self.home.mkdir(parents=True)
        self.ch = problems.open_channel(self.trial, self.home, {}, {}, [])
        self.ch.secrets = frozenset({SECRET, SHORT_SECRET})
        self.path = self.ch.path

    def tearDown(self):
        self.ch.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def collect(self) -> dict:
        return problems.collect(self.ch)

    def put(self, data: bytes) -> dict:
        self.path.write_bytes(data)
        return self.collect()

    def outside(self) -> Path:
        """ホスト側の別のフォルダ（報告先と同じ名前の、読まれてはいけない中身）。"""
        out = self.tmp / "outside"
        (out / problems.DIRNAME).mkdir(parents=True, exist_ok=True)
        for f in (out / problems.FILENAME, out / problems.DIRNAME / problems.FILENAME):
            f.write_text('{"message": "HOST-SECRET-CONTENT"}\n', encoding="utf-8")
        return out

    def assert_no_host(self, s: dict, root: Path | None = None) -> None:
        stored = (root or self.trial) / problems.OUT_NAME
        text = json.dumps(s) + (stored.read_text(encoding="utf-8") if stored.exists() else "")
        self.assertNotIn("HOST-SECRET-CONTENT", text)

    def test_absent_and_empty_reports(self):
        self.assertEqual(self.collect()["count"], 0)
        self.assertEqual(self.put(b"\n\n")["count"], 0)
        self.assertFalse((self.trial / problems.OUT_NAME).exists())

    def test_valid_entries_are_redacted_and_only_counts_go_to_the_record(self):
        s = self.put((json.dumps({"kind": "auth", "message": f"login failed with {SECRET} pin {SHORT_SECRET}"}) + "\n"
                      + json.dumps({"kind": "missing_file", "message": "token=abcdefgh123 と sk-ant-api03-ABCDEFGHIJKL"}) + "\n"
                      + json.dumps({"kind": "weird", "message": "Authorization: Bearer abcdefghijklmnop"}) + "\n").encode())
        self.assertEqual((s["count"], s["malformed"], s["dropped"], s["rejected"]), (3, 0, 0, None))
        self.assertEqual(s["kinds"], {"auth": 1, "missing_file": 1, "other": 1})  # 未知の kind は other
        self.assertNotIn("login", json.dumps(s, ensure_ascii=False))  # 記録には本文を入れない
        stored = (self.trial / problems.OUT_NAME).read_text(encoding="utf-8")
        for secret in (SECRET, SHORT_SECRET, "abcdefgh123", "sk-ant-api03-ABCDEFGHIJKL", "abcdefghijklmnop"):
            self.assertNotIn(secret, stored)
        self.assertIn("login failed with *** pin ***", stored)

    def test_malformed_lines_are_tolerated(self):
        s = self.put(b'not json\n[1, 2]\n{"kind": 3}\n{"message": ""}\n\xff\xfe broken\n{"message": "ok"}\n')
        self.assertEqual((s["count"], s["malformed"], s["kinds"]), (6, 5, {"unparsed": 5, "other": 1}))
        rows = [json.loads(x) for x in (self.trial / problems.OUT_NAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[0], {"kind": "unparsed", "message": "not json"})
        self.assertEqual(rows[5], {"kind": "other", "message": "ok"})

    def test_entry_count_and_length_limits(self):
        lines = [json.dumps({"kind": "other", "message": "x" * 5000})] + [json.dumps({"message": f"m{i}"}) for i in range(49)]
        s = self.put(("\n".join(lines) + "\n").encode())
        self.assertEqual((s["count"], s["dropped"]), (problems.MAX_ENTRIES, 50 - problems.MAX_ENTRIES))
        stored = [json.loads(x) for x in (self.trial / problems.OUT_NAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(stored), problems.MAX_ENTRIES)
        self.assertEqual(len(stored[0]["message"]), problems.MAX_ENTRY_CHARS)

    def test_oversized_file_is_not_read(self):
        s = self.put(b"x" * (problems.MAX_BYTES + 1))
        self.assertEqual((s["count"], s["rejected"]), (0, "too_large"))

    def test_symlinked_report_file_is_not_followed(self):
        os.symlink(self.outside() / problems.FILENAME, self.path)
        s = self.collect()
        self.assertEqual((s["count"], s["rejected"]), (0, "symlink"))
        self.assert_no_host(s)

    def test_transient_io_errors_are_io_error_not_a_report_rejection(self):
        """ハーネス側の一時的な I/O の失敗（EMFILE・ENFILE・EIO・ENOMEM・EAGAIN）は、報告が原因の理由（symlink・unreadable）に
        せず io_error にする。fd は漏らさない。"""
        self.path.write_text('{"message": "x"}\n', encoding="utf-8")
        for call, code in IO_FAILURES:
            with self.subTest(call=call, errno=errno.errorcode[code]):
                fake = FailingOs(call, code)
                with mock.patch.object(problems, "os", fake):
                    s = self.collect()
                self.assertEqual((s["count"], s["rejected"]), (0, problems.IO_ERROR))
                self.assertEqual(fake._fds, set())  # 開いた報告ファイルは閉じた
        self.assertEqual(self.collect()["count"], 1)  # 失敗がなければ同じ報告を読める

    def test_report_caused_open_errors_keep_their_reasons(self):
        """リンクへの差し替え（ELOOP）・ソケットなど（ENXIO）・権限（EACCES）は、従来どおり報告が原因の理由にする。"""
        self.path.write_text('{"message": "x"}\n', encoding="utf-8")
        for code, why in ((errno.ELOOP, "symlink"), (errno.ENXIO, "not_regular"), (errno.EACCES, "unreadable")):
            with self.subTest(errno=errno.errorcode[code]), mock.patch.object(problems, "os", FailingOs("open", code)):
                self.assertEqual(self.collect()["rejected"], why)

    def test_hardlinked_report_file_is_not_read(self):
        os.link(self.outside() / problems.FILENAME, self.path)
        s = self.collect()
        self.assertEqual((s["count"], s["rejected"]), (0, "hardlink"))
        self.assert_no_host(s)

    def test_report_dir_swapped_for_a_symlink_after_open(self):
        """solver が報告先のフォルダを動かしてリンクに差し替えても、起動前に開いたフォルダだけを読む。"""
        self.path.write_text('{"message": "before swap"}\n', encoding="utf-8")
        os.rename(self.path.parent, self.home / "moved")
        os.symlink(self.outside() / problems.DIRNAME, self.path.parent)
        s = self.collect()
        self.assert_no_host(s)
        self.assertEqual(s["count"], 1)  # 読んだのは元のフォルダ（動かした先）の中身

    def test_home_swapped_for_a_symlink_after_open(self):
        """一時ホーム自体をホストのフォルダへのリンクに差し替えても、その先は読まない。"""
        os.rename(self.home, self.trial / "home.old")
        os.symlink(self.outside(), self.home)
        s = self.collect()
        self.assert_no_host(s)
        self.assertEqual(s["count"], 0)

    def test_parent_swapped_for_a_symlink_after_open(self):
        """試行のフォルダ（一時ホームの親・problems.jsonl の置き場所）を差し替えても、その先は読まず、その先には書かない。"""
        self.path.write_text('{"message": "before swap"}\n', encoding="utf-8")
        out = self.outside()
        (out / "home").mkdir()
        os.symlink(out / problems.DIRNAME, out / "home" / problems.DIRNAME)
        host = out / problems.OUT_NAME
        host.write_text("HOST-ORIGINAL\n", encoding="utf-8")
        ino = host.stat().st_ino
        os.rename(self.trial, self.tmp / "trial.old")
        os.symlink(out, self.trial)
        s = self.collect()
        self.assertEqual(s["count"], 1)  # 読んだのも書いたのも、起動前に開いた元のフォルダ（動かした先）
        self.assert_no_host(s, self.tmp / "trial.old")
        self.assertIn("before swap", (self.tmp / "trial.old" / problems.OUT_NAME).read_text(encoding="utf-8"))
        self.assertEqual((host.read_text(encoding="utf-8"), host.stat().st_ino), ("HOST-ORIGINAL\n", ino))

    def test_save_replaces_a_planted_link_without_touching_its_target(self):
        """試行ルートに solver が置いた problems.jsonl のリンク・ハードリンクは名前ごと置き換え、その先（ホストのファイル）は変えない。"""
        host = self.tmp / "host.jsonl"
        for plant in (os.symlink, os.link):
            host.write_text("HOST-ORIGINAL\n", encoding="utf-8")
            plant(host, self.trial / problems.OUT_NAME)
            self.put(b'{"message": "mine"}\n')
            stored = self.trial / problems.OUT_NAME
            self.assertFalse(stored.is_symlink())
            self.assertEqual(os.stat(stored).st_nlink, 1)
            self.assertEqual(stat_mode(stored), 0o600)
            self.assertIn("mine", stored.read_text(encoding="utf-8"))
            self.assertEqual(host.read_text(encoding="utf-8"), "HOST-ORIGINAL\n", plant)
            stored.unlink()
        self.assertEqual([x.name for x in self.trial.iterdir() if x.name.endswith(".tmp")], [])  # 一時ファイルは残らない

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO がない")
    def test_fifo_is_not_read_and_does_not_hang(self):
        os.mkfifo(self.path)  # 読むと止まるもの（O_NONBLOCK で開き、fstat で通常ファイルでなければ読まない）
        self.assertEqual(self.collect()["rejected"], "not_regular")

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "開いている FD を数えられない")
    def test_report_swapped_for_a_directory_after_stat_does_not_leak_fds(self):
        """調べた（stat）あと開く前に、報告ファイルがフォルダへ差し替えられても、開いた FD を閉じて読まない（何度失敗しても FD は増えない）。
        差し替えは、開く前の stat だけを通常ファイルの結果にして再現する（実際に開くのはフォルダ）。"""
        self.path.mkdir()
        regular = self.tmp / "regular"
        regular.write_bytes(b"x")
        real_stat, reg = os.stat, os.stat(regular)

        def stat_before_swap(name, *a, **k):
            return reg if name == problems.FILENAME and k.get("dir_fd") == self.ch.dir_fd else real_stat(name, *a, **k)
        before = len(os.listdir("/proc/self/fd"))
        with mock.patch.object(problems.os, "stat", stat_before_swap):
            for _ in range(3):
                self.assertEqual(self.collect()["rejected"], "not_regular")
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)
        self.assertFalse((self.trial / problems.OUT_NAME).exists())

    def test_close_closes_every_fd_even_if_one_close_fails(self):
        """Channel.close の最初の os.close（報告先のフォルダ）が EIO で失敗しても、試行ルートのハンドルも閉じてから EIO を出す
        （FD の数は開く前に戻る）。2 回目の close は何もしない（解放済みの番号を閉じ直さない）。"""
        before = fd_count()
        fake = CloseEIO()
        with mock.patch.object(problems, "os", fake), self.assertRaises(OSError) as cm:
            self.ch.close()
        self.assertEqual(cm.exception.errno, errno.EIO)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fd_count(), before - 2)
        self.assertEqual((self.ch.dir_fd, self.ch.root_fd), (-1, -1))
        self.ch.close()
        self.assertEqual(fd_count(), before - 2)

    def test_open_channel_does_not_leak_fds_when_a_close_fails(self):
        """open_channel の途中で一時ホームのハンドルの close が EIO で失敗しても、開いた報告先と試行ルートのハンドルを閉じて
        元の EIO を出す（FD は増えない）。"""
        home = self.tmp / "trial2" / "home"
        home.mkdir(parents=True)
        before = fd_count()
        fake = CloseEIO()
        with mock.patch.object(problems, "os", fake), self.assertRaises(OSError) as cm:
            problems.open_channel(home.parent, home, {}, {}, [])
        self.assertEqual(cm.exception.errno, errno.EIO)
        self.assertEqual(len(fake.calls), 3)  # 一時ホーム（失敗）・報告先・試行ルート
        self.assertEqual(fd_count(), before)

    def test_open_refuses_anything_already_at_the_report_dir(self):
        """install などが先に置いたもの（通常ファイル・フォルダ・リンク）は使わない（失敗 → runner はその試行の報告を無効にする）。"""
        for make in (lambda d: d.write_text("x", encoding="utf-8"), lambda d: d.mkdir(),
                     lambda d: os.symlink(self.outside(), d)):
            home = Path(tempfile.mkdtemp(dir=self.tmp))
            make(home / problems.DIRNAME)
            with self.assertRaises(OSError):
                problems.open_channel(self.tmp, home, {}, {}, [])

    def test_open_refuses_a_symlinked_home_or_root(self):
        link = self.tmp / "homelink"
        os.symlink(self.outside(), link)
        with self.assertRaises(OSError):
            problems.open_channel(self.tmp, link, {}, {}, [])
        root = self.tmp / "rootlink"
        os.symlink(self.trial, root)
        with self.assertRaises(OSError):
            problems.open_channel(root, root / "home", {}, {}, [])

    def test_unsupported_environment_raises(self):
        d = Path(tempfile.mkdtemp(dir=self.tmp))
        with mock.patch.object(problems, "_DIR_FD", False), self.assertRaises(problems.Unsupported):
            problems.open_channel(d, d / "home", {}, {}, [])


class Secrets(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report secrets "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_secret_values_regardless_of_length(self):
        cred = self.tmp / "auth.json"
        cred.write_text(json.dumps({"tokens": {"refresh_token": "rt-0123456789abcdef", "id": "ab1"}, "pin_secret": "q7",
                                    "subscriptionType": "pro", "account_id": "0123456789abcdef0123"}), encoding="utf-8")
        got = problems.secret_values({"MY_API_KEY": "value-12345", "PATH": "/usr/bin:/bin:/x", "X_TOKEN": "short", "A_AUTH": "k",
                                      "DB_PASSWORD": f" {FLAG_SECRET} ", "EMPTY_TOKEN": "  "},
                                     {"SOME_SECRET": "profile-secret-1"}, [cred])
        # 名前が秘密らしい変数・認証の値は短くても（off でも）伏せる値に入れる。名前が秘密らしくない短い値（subscriptionType）は入れない
        self.assertEqual(got, {"value-12345", "short", "k", FLAG_SECRET, "profile-secret-1", "rt-0123456789abcdef", "ab1", "q7",
                               "0123456789abcdef0123"})

    def test_short_values_are_redacted_only_as_whole_words(self):
        """16 文字未満の伏せる値は単語・値として丸ごと現れたときだけ伏せ、長い値は本文のどこにあっても伏せる。"""
        secrets = {FLAG_SECRET, SHORT_SECRET, SECRET}
        for text, want in (
                (f"pw {FLAG_SECRET} (office, offset, takeoff)", "pw *** (office, offset, takeoff)"),
                (json.dumps({"pin": FLAG_SECRET, "mode": "offline"}), json.dumps({"pin": "***", "mode": "offline"})),
                (f"{SHORT_SECRET}/{SHORT_SECRET}.x a{SHORT_SECRET} {SHORT_SECRET}_1", "***/***.x ak9Z k9Z_1"),
                (f"x{SECRET}y {SECRET}", "x***y ***")):
            self.assertEqual(problems.redact(text, secrets), want)

    def test_missing_credential_copy_raises(self):
        """複製した認証ファイル（tp.lent）が消えていれば、伏せる値が欠けるので読めないときと同じく例外（報告を無効にする）。"""
        with self.assertRaises(problems.CredentialUnreadable) as cm:
            problems.secret_values({}, {}, [self.tmp / "missing.json"])
        self.assertIn("missing.json: missing", str(cm.exception))
        self.assertNotIn(str(self.tmp), str(cm.exception))

    @unittest.skipUnless(hasattr(os, "mkfifo") and os.name != "nt", "FIFO・リンクがない")
    def test_unreadable_or_malformed_credentials_raise_without_hanging(self):
        """認証ファイルを読めない（FIFO・リンク・巨大）・JSON でないときは、伏せる値が欠けるので例外（runner は報告を無効にする）。"""
        fifo, link, big, bad, binary = (self.tmp / n for n in ("fifo.json", "link.json", "big.json", "bad.json", "bin.json"))
        os.mkfifo(fifo)
        host = self.tmp / "host.json"
        host.write_text(json.dumps({"t": "host-value-0123456789"}), encoding="utf-8")
        os.symlink(host, link)
        big.write_bytes(b'{"t": "' + b"a" * (problems.MAX_CREDENTIAL_BYTES + 1) + b'"}')
        bad.write_text("not json {{{", encoding="utf-8")
        binary.write_bytes(b"\xff\xfe\x00")
        for f, why in ((fifo, "not_regular"), (link, "symlink"), (big, "too_large"), (bad, "JSON"), (binary, "JSON")):
            with self.assertRaises(problems.CredentialUnreadable) as cm:
                problems.secret_values({}, {}, [f])
            self.assertIn(why, str(cm.exception))
            self.assertNotIn(str(self.tmp), str(cm.exception))  # 理由にはファイル名だけ（ホストのパスを記録に入れない）

    @unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境")
    def test_open_channel_fails_before_creating_anything_when_credentials_are_unreadable(self):
        home = self.tmp / "home"
        home.mkdir()
        bad = self.tmp / "bad.json"
        bad.write_text("{", encoding="utf-8")
        for f in (bad, self.tmp / "gone.json"):
            with self.assertRaises(problems.CredentialUnreadable):
                problems.open_channel(self.tmp, home, {}, {}, [f])
            self.assertFalse((home / problems.DIRNAME).exists())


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

    def test_python_built_profiles_get_distinct_cache_keys(self):
        """dataclasses.replace で既定 off のフラグ（show_limits・problem_report）を変えたプロファイルも、YAML と同じく
        キャッシュキーが分かれる（実際の値を見る）。off（YAML の省略・false、replace で false）のハッシュは従来どおり。"""
        task = load_task(EX / "tasks" / "arithmetic-no-skill.yaml")
        opt = runner.RunOptions()
        flags = {"off": {}, "limits": {"show_limits": True}, "report": {"problem_report": True},
                 "both": {"show_limits": True, "problem_report": True}}
        for pid, golden in GOLDEN.items():
            src = (EX / "profiles" / f"{pid}.yaml").read_text(encoding="utf-8")
            base = load_profile(EX / "profiles" / f"{pid}.yaml")
            keys = {}
            for name, kw in flags.items():
                with self.subTest(pid=pid, flags=name):
                    built = dataclasses.replace(base, **kw)
                    (self.tmp / f"{name}.yaml").write_text(src + "".join(f"\n{k}: true\n" for k in kw), encoding="utf-8")
                    from_yaml = load_profile(self.tmp / f"{name}.yaml")
                    self.assertEqual((built.content_hash(), built.harness_hash()),
                                     (from_yaml.content_hash(), from_yaml.harness_hash()))  # YAML と同じ値
                    keys[name] = runner.cache_key(task, built, "1.0", 0, opt)
            self.assertEqual(len(set(keys.values())), len(flags), keys)  # off・各フラグ・両方ですべて別のキー
            self.assertEqual(base.content_hash(), golden)
            for kw in ({"show_limits": False}, {"problem_report": False}):
                self.assertEqual(dataclasses.replace(base, **kw).content_hash(), golden)
            (self.tmp / "false.yaml").write_text(src + "\nshow_limits: false\nproblem_report: false\n", encoding="utf-8")
            self.assertEqual(load_profile(self.tmp / "false.yaml").content_hash(), golden)
            # YAML で on にしたプロファイルを replace で off に戻すと、off のキーに戻る（raw に残った true を使わない）
            on = load_profile(self.tmp / "both.yaml")
            self.assertEqual(dataclasses.replace(on, show_limits=False, problem_report=False).content_hash(), golden)

    def test_mutating_flags_after_hashing_changes_the_key(self):
        """ハッシュを計算したあとに属性を直接書き換えても（p.show_limits = True など）古いハッシュを返さない。off・各フラグ・両方で
        キャッシュキーが分かれ、YAML の同じ設定と同じ値になる。off に戻すと既定のハッシュ（GOLDEN）・キーに戻る。trust_workdir も同じ。"""
        task = load_task(EX / "tasks" / "arithmetic-no-skill.yaml")
        opt = runner.RunOptions()
        for pid, golden in GOLDEN.items():
            src = (EX / "profiles" / f"{pid}.yaml").read_text(encoding="utf-8")
            p = load_profile(EX / "profiles" / f"{pid}.yaml")
            keys = {}
            for name, kw in FLAGS.items():
                with self.subTest(pid=pid, flags=name):
                    for k in OPT_IN_KEYS:
                        setattr(p, k, kw.get(k, False))
                    (self.tmp / f"{name}.yaml").write_text(src + "".join(f"\n{k}: true\n" for k in kw), encoding="utf-8")
                    from_yaml = load_profile(self.tmp / f"{name}.yaml")
                    self.assertEqual((p.content_hash(), p.harness_hash()), (from_yaml.content_hash(), from_yaml.harness_hash()))
                    keys[name] = runner.cache_key(task, p, "1.0", 0, opt)
            self.assertEqual(len(set(keys.values())), len(FLAGS), keys)
            p.show_limits = p.problem_report = False
            self.assertEqual(p.content_hash(), golden)
            self.assertEqual(runner.cache_key(task, p, "1.0", 0, opt), keys["off"])
            p.trust_workdir = False
            self.assertNotEqual(p.content_hash(), golden)
            p.trust_workdir = True
            self.assertEqual(p.content_hash(), golden)

    def test_report_cache_version_is_only_in_keys_with_reporting_on(self):
        """報告の読み取りの版は problem_report が on のキャッシュキーにだけ入る（off・show_limits だけのキーは c30bbb7 と同じ）。"""
        task = load_task(EX / "tasks" / "arithmetic-no-skill.yaml")
        opt = runner.RunOptions()
        for pid in GOLDEN:
            base = load_profile(EX / "profiles" / f"{pid}.yaml")
            for kw in ({}, {"show_limits": True}, {"problem_report": False}):
                with self.subTest(pid=pid, kw=kw):
                    p = dataclasses.replace(base, **kw)
                    self.assertEqual(runner.cache_key(task, p, "1.0", 0, opt, routes="r"), legacy_key(task, p, "1.0", 0, opt, routes="r"))
            on = dataclasses.replace(base, problem_report=True)
            self.assertNotEqual(runner.cache_key(task, on, "1.0", 0, opt, routes="r"), legacy_key(task, on, "1.0", 0, opt, routes="r"))

    def test_html_explains_every_rejection_reason_and_what_is_not_cached(self):
        """HTML の「問題の報告」の説明に、読まなかった理由のすべて（reference と同じ。unreadable・io_error を含む）と、一時的な
        I/O の失敗の試行を保存しないことがある。"""
        rec = TrialRecord(run_id="r", task_id="t", profile_id="p", agent="claude_code", trial=0, cache_key="k", task_hash="h",
                          profile_hash="h", cli_version=None, meta={"problems": problems.summary()})
        html = "".join(report._problems_section([rec]))
        note = html[html.index("<div class='mut'>"):]
        for reason in ("symlink", "hardlink", "not_regular", "too_large", "unreadable", problems.IO_ERROR, "error: "):
            self.assertIn(reason, note)
        self.assertIn("一時的な I/O の失敗で報告を読めなかった試行は保存しない", note)

    def codex(self, sbx: str = "workspace-write") -> tuple[CodexAdapter, object]:
        (self.tmp / "c.yaml").write_text(f"id: c\nagent: codex\ncodex_sandbox: {sbx}\n", encoding="utf-8")
        prof = load_profile(self.tmp / "c.yaml")
        return CodexAdapter(prof, ["codex"]), prof

    def test_codex_adds_the_report_folder_with_add_dir_and_never_touches_user_config(self):
        d = self.tmp / "home" / problems.DIRNAME
        a, prof = self.codex()
        self.assertEqual(a.report_args(prof, d), ["--add-dir", str(d)])
        task = load_task(EX / "tasks" / "arithmetic-no-skill.yaml")
        key = "sandbox_workspace_write.writable_roots"
        for extra in (["-c", f'{key}=["/orig"]'], [f'-c{key}=["/orig"]'], ["--config", f'{key}=["/orig"]'],
                      [f'--config={key}=["/orig"]'], ["-c", 'sandbox_workspace_write={writable_roots=["/orig"]}']):
            argv = a.build_cmd(task, prof, self.tmp, extra + a.report_args(prof, d))
            self.assertEqual(argv[-len(extra) - 3:], extra + ["--add-dir", str(d), "-"], extra)  # 利用者の指定はそのまま
        for sbx in ("read-only", "danger-full-access"):
            a2, p2 = self.codex(sbx)
            self.assertEqual(a2.report_args(p2, d), [])
        prof = load_profile(EX / "profiles" / "claude-baseline.yaml")
        self.assertEqual(ClaudeAdapter(prof, ["claude"]).report_args(prof, d), [])

    def test_lint_warns_about_process_graders_and_mixed_arms(self):
        tasks = load_tasks([str(EX / "tasks")])
        base = [load_profile(EX / "profiles" / f"{pid}.yaml") for pid in GOLDEN]
        self.assertFalse([w for w in lint(tasks, base) if "problem_report" in w])  # off だけなら何も足さない
        on = []
        for pid in GOLDEN:
            (self.tmp / f"{pid}.yaml").write_text((EX / "profiles" / f"{pid}.yaml").read_text(encoding="utf-8")
                                                  + "\nproblem_report: true\n", encoding="utf-8")
            on.append(load_profile(self.tmp / f"{pid}.yaml"))
        process = {t.id for t in tasks if any(g.kind == "process" for g in t.graders)}
        self.assertTrue(process)
        warns = [w for w in lint(tasks, on) if "problem_report" in w]
        self.assertEqual({w.split(":")[0] for w in warns}, process)
        self.assertTrue(all("過程の採点" in w and "漏洩検査" in w for w in warns))
        mixed = [w for w in lint(tasks, [base[0], on[1]]) if "混ざっています" in w]
        self.assertEqual(len(mixed), 1)
        self.assertIn("同じ設定", mixed[0])
        code, out = run_cli("validate", "--tasks", str(EX / "tasks"), "--profiles", str(EX / "profiles" / "claude-baseline.yaml"),
                            str(self.tmp / "codex-baseline.yaml"))
        self.assertEqual(code, 0, out)
        self.assertIn("混ざっています", out)

    def test_writing_the_report_is_not_a_leak(self):
        td = self.tmp / "out" / "run" / "trials" / "t" / "p" / "0"
        (td / "workdir").mkdir(parents=True)
        path = td / "home" / problems.DIRNAME / problems.FILENAME
        path.parent.mkdir(parents=True)
        calls = [{"name": "Bash", "input": {"command": f"echo '{{\"message\": \"x\"}}' >> \"${problems.ENV}\""}},
                 {"name": "Bash", "input": {"command": f"echo x >> {path}"}},
                 {"name": "Write", "input": {"file_path": str(path), "content": "{}"}}]
        r = leak_check(calls, "", td, [self.tmp / "out"])
        self.assertEqual(r["hits"], [], r)


@unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境")
class RunE2E(unittest.TestCase):
    """runner を通した試験。偽 CLI は報告を書き、本物と同じ形のツールイベントを出す。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report "))
        self.ex = self.tmp / "examples"
        shutil.copytree(EX, self.ex)
        (self.ex / "tasks" / "report-no-tools.yaml").write_text(NO_TOOLS_TASK, encoding="utf-8")
        self.patch = mock.patch.dict(os.environ, {"FAKE_PROMPT_LOG": str(self.tmp / "prompts.jsonl"), "FAKE_STATE_DIR": str(self.tmp),
                                                  "AHE_TEST_API_TOKEN": SECRET, "AHE_TEST_PIN_SECRET": SHORT_SECRET,
                                                  "AHE_TEST_DB_PASSWORD": FLAG_SECRET})
        self.patch.start()
        os.environ.pop("FAKE_PROBLEM_REPORT", None)

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def profiles(self, on: bool, extra: str = "") -> None:
        for f in (self.ex / "profiles").glob("*.yaml"):
            fake = FAKE / ("fake_claude.py" if "claude" in f.name else "fake_codex.py")
            src = (EX / "profiles" / f.name).read_text(encoding="utf-8")
            f.write_text(src + f"\nexecutable: [{json.dumps(PY)}, {json.dumps(str(fake))}]\n" + SUFFIX
                         + ("problem_report: true\n" if on else "") + extra, encoding="utf-8")

    def run_eval(self, mode: str | None, on: bool = True, *, llm: bool = False, cache: bool = False,
                 extra: str = "", name: str = "") -> tuple[Path, list[dict], dict]:
        self.profiles(on, extra)
        env = {"FAKE_PROBLEM_REPORT": mode} if mode else {}
        out = self.tmp / f"out-{mode}-{on}-{llm}-{cache}{name}"
        args = ["run", "--tasks", str(self.ex / "tasks"), "--profiles", str(self.ex / "profiles"), "--tag", "smoke",
                "--out", str(out), "--baseline", "claude-baseline", "--keep", "all"]
        args += ["--cache-dir", str(self.tmp / "cache")] if cache else ["--no-cache"]
        args += ["--judge-agent", "claude_code", "--judge-executable", PY, str(FAKE / "fake_claude.py")] if llm else ["--no-llm"]
        with mock.patch.dict(os.environ, env):
            code, log = run_cli(*args)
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

    @staticmethod
    def gate(cur: Path, prev: Path) -> tuple[int, str]:
        return run_cli("gate", "--current", str(cur), "--previous", str(prev), "--margin", "0.05", "--min-tasks", "2")

    def test_off_has_no_env_no_prompt_text_and_no_record(self):
        """off（書かない・false）は環境変数もプロンプトの案内も記録もなく、プロンプトのバイト列・ハッシュ・規則のハッシュは同じ。"""
        _, recs, summary = self.run_eval("ok", on=False)  # 偽 CLI は書こうとするが、環境変数がないので書けない
        absent = self.prompts()
        for row in absent:
            self.assertIsNone(row["report_env"])
            self.assertNotIn(problems.ENV, row["prompt"])
        for r in recs:
            self.assertNotIn("problems", r["meta"])
            self.assertFalse((Path(r["trial_dir"]) / problems.OUT_NAME).exists())
        _, recs2, summary2 = self.run_eval("ok", on=False, extra="problem_report: false\n", name="-false")
        self.assertEqual(sorted(json.dumps(x, sort_keys=True) for x in self.prompts()),
                         sorted(json.dumps(x, sort_keys=True) for x in absent))
        self.assertEqual({p: s["profile_hash"] for p, s in summary2["profiles"].items()},
                         {p: s["profile_hash"] for p, s in summary["profiles"].items()})
        self.assertEqual([v["rules_hash"] for v in summary2["verdicts"]], [v["rules_hash"] for v in summary["verdicts"]])
        self.assertEqual(self.grading(recs2, summary2), self.grading(recs, summary))

    def test_on_collects_reports_and_records_the_write_as_a_normal_tool_call(self):
        run, recs, _ = self.run_eval("ok")
        rows = self.prompts()
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(problems.ENV, row["prompt"])
            self.assertIn(row["report_env"], row["prompt"])
            self.assertTrue(row["report_env"].endswith(f"{problems.DIRNAME}{os.sep}{problems.FILENAME}"))
        for r in recs:
            td = Path(r["trial_dir"])
            p = r["meta"]["problems"]
            self.assertEqual((p["count"], p["kinds"]), (2, {"missing_file": 1, "auth": 1}), r["meta"])
            self.assertFalse((td / "home").exists())  # 一時ホームは消えている（読んだのは消す前）
            self.assertIn("data.csv", (td / problems.OUT_NAME).read_text(encoding="utf-8"))
            self.assertIn("data.csv", (td / "stdout.jsonl").read_text(encoding="utf-8"))  # 生ログからは隠さない
            self.assertEqual(sum(problems.ENV in json.dumps(c) for c in r["tool_calls"]), 2, r["tool_calls"])
            self.assertTrue(r["valid"], r["error"])
        self.assertIn("問題の報告", (run / "report.html").read_text(encoding="utf-8"))

    def test_report_body_is_redacted_and_records_hold_only_counts(self):
        """problems.jsonl の本文は伏せる（長い秘密・短い秘密・値が off の秘密。office は残す）。trials.jsonl・キャッシュの
        meta.problems と HTML の「問題の報告」には本文を入れない。一方、報告の書き込みのコマンドの本文はほかのツール呼び出しと
        同じく伏せずに tool_calls（trials.jsonl・キャッシュ）に残る（Claude Code・Codex とも。ドキュメントのとおり）。"""
        for mode in ("ok", "write"):
            run, recs, _ = self.run_eval(mode, cache=True)
            for r in recs:
                p = r["meta"]["problems"]
                self.assertGreaterEqual(p["count"], 1, mode)
                stored = (Path(r["trial_dir"]) / problems.OUT_NAME).read_text(encoding="utf-8")
                for s in (SECRET, SHORT_SECRET):
                    self.assertNotIn(s, stored, mode)
                self.assertNotIn("login failed", json.dumps(p, ensure_ascii=False))
                self.assertNotIn("が使えません", json.dumps(p, ensure_ascii=False))
                if mode == "ok":
                    self.assertIn("pin *** / pw *** (office)", stored)
                self.assertIn(SECRET, json.dumps(r["tool_calls"], ensure_ascii=False), (mode, r["profile_id"]))  # 伏せずに残る
            self.assertEqual({r["agent"] for r in recs}, {"claude_code", "codex"})
            cached = [json.loads(f.read_text(encoding="utf-8")) for f in (self.tmp / "cache").rglob("*.json")]
            self.assertTrue(cached, "キャッシュが書かれている")
            self.assertEqual(len(cached), len(recs))
            for c in cached:  # キャッシュも同じ: tool_calls には残り、meta.problems には入らない
                self.assertIn(SECRET, json.dumps(c["tool_calls"], ensure_ascii=False), (mode, c["profile_id"]))
                self.assertNotIn(SECRET, json.dumps(c["meta"]["problems"], ensure_ascii=False))
            html = (run / "report.html").read_text(encoding="utf-8")
            section = html[html.index("問題の報告"):html.index("実行環境の記録")]
            for body in ("login failed", "が使えません", "data.csv がありません", SECRET):
                self.assertNotIn(body, section, mode)
                self.assertNotIn(body, json.dumps([c.get("meta", {}).get("problems") for c in cached if isinstance(c, dict)],
                                                  ensure_ascii=False), mode)
            shutil.rmtree(self.tmp / "cache")

    def test_report_content_does_not_change_grading_verdict_or_gate(self):
        """ファイルだけの報告（ツールイベントなし）は、中身にかかわらず採点・除外・結論・gate を変えない。"""
        base_run, base_recs, base_sum = self.run_eval(None)  # on だが報告なし
        expected = self.grading(base_recs, base_sum)
        self.assertTrue(expected[1], "結論が出る構成で比べる")
        gate_expected = self.gate(base_run, base_run)
        for r in base_recs:
            self.assertEqual(r["meta"]["problems"]["count"], 0)
        for mode in ("malformed", "many", "oversize", "symlink", "dirlink"):
            run, recs, summary = self.run_eval(mode)
            self.assertEqual(self.grading(recs, summary), expected, mode)
            self.assertEqual(self.gate(run, base_run), gate_expected, mode)
            self.assertEqual(self.gate(base_run, run), gate_expected, mode)
        _, off_recs, off_sum = self.run_eval(None, on=False)
        self.assertEqual(self.grading(off_recs, off_sum), expected)  # off とも同じ（偽 CLI は案内で振る舞いを変えない）

    def test_report_writes_count_for_process_graders(self):
        """報告の書き込みは通常のツール呼び出し: ツールを使わないことが合格条件のタスクでは不合格になる（結果を見る採点は同じ）。"""
        _, base_recs, _ = self.run_eval(None)
        _, recs, _ = self.run_eval("ok")
        base = {(r["task_id"], r["profile_id"]): r for r in base_recs}

        def outcome(rec: dict) -> list:
            return [g for g in rec["grader_results"] if g["type"] not in PROCESS_GRADERS]
        for r in recs:
            b = base[(r["task_id"], r["profile_id"])]
            self.assertEqual(outcome(r), outcome(b), r["task_id"])
            if r["task_id"] == "report-no-tools":
                self.assertTrue(b["passed"])
                self.assertFalse(r["passed"], r["grader_results"])

    def test_llm_judging_is_unaffected_by_report_content(self):
        task = self.ex / "tasks" / "csv-summary-insight.yaml"
        task.write_text(task.read_text(encoding="utf-8").replace("tags: [full]", "tags: [full, smoke]"), encoding="utf-8")
        _, base_recs, _ = self.run_eval(None, llm=True)
        _, recs, _ = self.run_eval("malformed", llm=True)

        def llm(rs):
            return sorted((r["task_id"], r["profile_id"], json.dumps([g for g in r["grader_results"] if g["type"] == "llm"]))
                          for r in rs)
        self.assertTrue(any(g["type"] == "llm" and g["status"] in ("pass", "fail") for r in base_recs for g in r["grader_results"]))
        self.assertEqual(llm(recs), llm(base_recs))

    def test_report_writes_are_leak_checked(self):
        """報告の本文に評価の答えの置き場所があれば、ほかの操作と同じく漏洩として除外する（組み合わせたコマンドも）。"""
        for mode in ("leaky", "sneaky"):
            _, recs, _ = self.run_eval(mode)
            for r in recs:
                self.assertEqual(r["invalid_reason"], "leak", (mode, r["task_id"], r["profile_id"], r["error"]))

    def test_bad_reports_are_recorded_but_never_followed(self):
        # dirlink: solver がフォルダを消してリンクに差し替える → 起動前に開いたフォルダ（消えた）だけを見る（報告なし・理由なし）
        for mode, rejected in (("oversize", "too_large"), ("symlink", "symlink"), ("dirlink", None)):
            run, recs, _ = self.run_eval(mode)
            for r in recs:
                self.assertEqual(r["meta"]["problems"]["rejected"], rejected, (mode, r["meta"]))
                self.assertEqual(r["meta"]["problems"]["count"], 0)
            self.assertNotIn("HOST-SECRET-CONTENT", (run / "trials.jsonl").read_text(encoding="utf-8"))
        _, recs, _ = self.run_eval("many")
        self.assertEqual({(r["meta"]["problems"]["count"], r["meta"]["problems"]["dropped"]) for r in recs},
                         {(problems.MAX_ENTRIES, 30)})

    def test_prepare_failure_disables_only_the_report(self):
        """install が一時ホームに .problem-report という通常ファイルを置いても、評価は止まらず、その試行の報告だけを無効にする。"""
        install = f"install: [{{run: 'touch {{home}}/{problems.DIRNAME}'}}]\n"
        _, off_recs, off_sum = self.run_eval("ok", on=False, extra=install)
        self.prompts()
        run, recs, summary = self.run_eval("ok", extra=install)
        for r in recs:
            self.assertIn("FileExistsError", r["meta"]["problems"]["disabled"], r["meta"])
            self.assertTrue(r["valid"], r["error"])
        for row in self.prompts():
            self.assertIsNone(row["report_env"])
            self.assertNotIn(problems.ENV, row["prompt"])
        self.assertEqual(self.grading(recs, summary), self.grading(off_recs, off_sum))
        self.assertIn("無効", (run / "report.html").read_text(encoding="utf-8"))

    def test_unreadable_credentials_disable_only_the_report(self):
        """複製した認証ファイルを読めない（ここでは JSON でない）試行は、報告だけを無効にして理由を残し、試行は続ける。"""
        bad = self.tmp / "bad.json"
        bad.write_text("not json {{{", encoding="utf-8")
        real = problems.open_channel

        def with_bad(root, home, environ, extra_env, files):
            return real(root, home, environ, extra_env, list(files) + [bad])
        with mock.patch.object(problems, "open_channel", with_bad):
            _, recs, _ = self.run_eval("ok")
        for r in recs:
            self.assertIn("CredentialUnreadable", r["meta"]["problems"]["disabled"], r["meta"])
            self.assertTrue(r["valid"], r["error"])
            self.assertFalse(any(problems.ENV in json.dumps(c) for c in r["tool_calls"]))
        for row in self.prompts():
            self.assertIsNone(row["report_env"])

    def test_lent_credential_removed_after_copy_disables_the_report_and_add_dir(self):
        """複製した認証ファイル（tp.lent）を install が消したら、報告を無効にし（CredentialUnreadable）、Codex に --add-dir も足さない。
        本物の認証には触れない（複製は偽の関数で、試行の設定ディレクトリに置く）。"""
        def fake_copy(agent, tp):
            dst = tp.config_dir / "auth.json"
            dst.write_text(json.dumps({"tokens": {"access_token": "lent-token-0123456789"}}), encoding="utf-8")
            tp.lent.append(credentials.Lent(agent, dst, dst, "x"))
        argv_log = self.tmp / "argv.jsonl"
        install = "copy_credentials: true\ninstall: [{run: 'rm {config_dir}/auth.json'}]\n"
        with mock.patch.object(runner, "copy_credentials", fake_copy), mock.patch.object(credentials, "preflight", lambda *a, **k: None), \
                mock.patch.dict(os.environ, {"FAKE_ARGV_LOG": str(argv_log)}):
            _, recs, _ = self.run_eval("ok", extra=install)
        self.assertEqual({r["agent"] for r in recs}, {"claude_code", "codex"})
        for r in recs:
            self.assertIn("CredentialUnreadable", r["meta"]["problems"]["disabled"], r["meta"])
            self.assertIn("auth.json: missing", r["meta"]["problems"]["disabled"])
            self.assertTrue(r["valid"], r["error"])
        for row in self.prompts():
            self.assertIsNone(row["report_env"])
        argvs = [json.loads(x)["argv"] for x in argv_log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any("exec" in a for a in argvs), "Codex の試行が動いた")
        self.assertFalse([a for a in argvs if "--add-dir" in a])

    def test_substituted_profile_env_values_are_redacted(self):
        """profile.env の {home} などを置き換えたあとの値（試行に実際に渡す値）も伏せる値に入れる。"""
        extra = "env: {EXAMPLE_PASSWORD: 'test-{home}-value'}\n"
        _, recs, _ = self.run_eval("envsecret", extra=extra)
        for r in recs:
            value = f"test-{Path(r['trial_dir']) / 'home'}-value"
            stored = (Path(r["trial_dir"]) / problems.OUT_NAME).read_text(encoding="utf-8")
            self.assertNotIn(value, stored, r["profile_id"])
            self.assertNotIn("-value", stored)
            self.assertIn("db login with *** failed", stored)

    def test_trial_root_swapped_after_the_solver_does_not_touch_the_host_file(self):
        """solver が終わったあと（隔離なし）、試行のフォルダを、既存の problems.jsonl があるホストのフォルダへのリンクに差し替えても、
        runner の保存経路はリンクの先を消さず・書き換えない（起動前に固定した元のフォルダに書く）。"""
        host = self.tmp / "host-side"
        host.mkdir()
        (host / problems.OUT_NAME).write_text("HOST-ORIGINAL\n", encoding="utf-8")
        ino = (host / problems.OUT_NAME).stat().st_ino
        moved: list[Path] = []
        real = runner.run_process

        def run_then_swap(cmd, cwd, *a, **k):
            pr = real(cmd, cwd, *a, **k)
            root = Path(cwd).parent  # 試行ルート（作業ディレクトリの親）
            os.rename(root, root.with_name(root.name + ".moved"))
            os.symlink(host, root)
            moved.append(root.with_name(root.name + ".moved"))
            return pr
        self.profiles(True)
        prof = self.ex / "profiles" / "claude-baseline.yaml"
        with mock.patch.object(runner, "run_process", run_then_swap), mock.patch.dict(os.environ, {"FAKE_PROBLEM_REPORT": "ok"}):
            run_cli("run", "--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles", str(prof),
                    "--out", str(self.tmp / "out-swap"), "--no-cache", "--no-llm", "--keep", "all")
        self.assertEqual(len(moved), 1)
        self.assertEqual(((host / problems.OUT_NAME).read_text(encoding="utf-8"), (host / problems.OUT_NAME).stat().st_ino),
                         ("HOST-ORIGINAL\n", ino))
        self.assertIn("data.csv", (moved[0] / problems.OUT_NAME).read_text(encoding="utf-8"))
        self.assertFalse((moved[0] / problems.OUT_NAME).is_symlink())

    def cached(self) -> list[dict]:
        return [json.loads(f.read_text(encoding="utf-8")) for f in sorted((self.tmp / "cache").glob("*.json"))]

    def test_disabled_trials_are_never_cached_or_reused(self):
        """報告を無効にした試行（案内・環境変数なし）は、problem_report: true のキーで保存しない。報告の読み取りがハーネス側で
        失敗した試行も保存しない。あとで正常に動いた同じキーの試行に、無効だった結果を渡さない（以前の版が保存したものも）。"""
        with mock.patch.object(problems, "_DIR_FD", False):
            _, recs, _ = self.run_eval("ok", cache=True, name="-disabled")
        self.assertTrue(recs and all(r["meta"]["problems"].get("disabled") and r["valid"] for r in recs), recs)
        self.assertEqual(self.cached(), [])
        with mock.patch.object(problems, "collect", side_effect=RuntimeError("boom")):
            _, recs, _ = self.run_eval("ok", cache=True, name="-error")
        self.assertTrue(all(r["meta"]["problems"]["rejected"] == "error: RuntimeError" for r in recs), recs)
        self.assertEqual(self.cached(), [])
        _, recs, _ = self.run_eval("ok", cache=True, name="-ok")
        self.assertTrue(recs and not any(r["from_cache"] for r in recs))
        self.assertEqual({r["meta"]["problems"]["count"] for r in recs}, {2})
        stored = self.cached()
        self.assertEqual(len(stored), len(recs))
        self.prompts()
        # 以前の版が保存した、無効の試行の結果（同じキー）があっても使わずに実行し直す
        for f in (self.tmp / "cache").glob("*.json"):
            d = json.loads(f.read_text(encoding="utf-8"))
            d["meta"]["problems"] = problems.summary("Unsupported: old")
            f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        _, recs, _ = self.run_eval("ok", cache=True, name="-stale")
        self.assertTrue(recs and not any(r["from_cache"] for r in recs))
        self.assertTrue(all(r["meta"]["problems"]["count"] == 2 and "disabled" not in r["meta"]["problems"] for r in recs))
        self.assertTrue(all(row["report_env"] for row in self.prompts()))
        _, recs, _ = self.run_eval("ok", cache=True, name="-hit")  # 正常な結果は従来どおり再利用する
        self.assertTrue(recs and all(r["from_cache"] for r in recs))

    def test_transient_read_failures_are_never_cached_or_reused(self):
        """報告の読み取りがハーネス側の一時的な I/O の失敗（os.open の EMFILE、os.read・os.fstat の EIO）で失敗した試行は
        io_error として残し、保存しない（以前の版が保存したものも再利用しない）。報告が原因の理由（symlink）は従来どおり保存する。"""
        for call, code in (("open", errno.EMFILE), ("read", errno.EIO), ("fstat", errno.EIO)):
            with self.subTest(call=call), mock.patch.object(problems, "os", FailingOs(call, code)):
                _, recs, _ = self.run_eval("ok", cache=True, name=f"-io-{call}")
                self.assertTrue(recs and all(r["meta"]["problems"]["rejected"] == problems.IO_ERROR and r["valid"] for r in recs), recs)
                self.assertEqual(self.cached(), [])
        _, recs, _ = self.run_eval("symlink", cache=True, name="-link")
        self.assertTrue(recs and all(r["meta"]["problems"]["rejected"] == "symlink" for r in recs), recs)
        self.assertEqual(len(self.cached()), len(recs))
        for f in (self.tmp / "cache").glob("*.json"):  # 以前の版が io_error の試行を保存していた場合
            d = json.loads(f.read_text(encoding="utf-8"))
            d["meta"]["problems"]["rejected"] = problems.IO_ERROR
            f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        _, recs, _ = self.run_eval("ok", cache=True, name="-after-io")
        self.assertTrue(recs and not any(r["from_cache"] for r in recs))
        self.assertEqual({(r["meta"]["problems"]["count"], r["meta"]["problems"]["rejected"]) for r in recs}, {(2, None)})

    def test_results_cached_by_the_previous_report_version_are_not_reused(self):
        """c30bbb7 は一時的な I/O の失敗を symlink・unreadable として保存しえた。on のキーには報告の読み取りの版が入るので、以前の版の
        キー（版なし）で保存されたそれらの結果は再利用せず実行し直す（以前のキーのままなら再利用される＝対照）。off のキーは変わらず、
        以前の版が保存した off の結果は従来どおり再利用する。"""
        with mock.patch.object(runner, "cache_key", legacy_key):
            _, recs, _ = self.run_eval("ok", cache=True, name="-old")
            _, off, _ = self.run_eval("ok", on=False, cache=True, name="-old-off")
        stored = sorted((self.tmp / "cache").glob("*.json"))
        self.assertEqual(len(stored), len(recs) + len(off))
        reasons = itertools.cycle(("symlink", "unreadable"))
        for f in stored:  # 以前の版が、一時的な I/O の失敗を報告が原因の理由として保存した結果
            d = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(d["meta"].get("problems"), dict):
                d["meta"]["problems"].update(count=0, kinds={}, rejected=next(reasons))
                f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(runner, "cache_key", legacy_key):
            _, hit, _ = self.run_eval("ok", cache=True, name="-old-hit")
        self.assertTrue(hit and all(r["from_cache"] for r in hit))
        self.assertEqual({r["meta"]["problems"]["rejected"] for r in hit}, {"symlink", "unreadable"})
        _, recs, _ = self.run_eval("ok", cache=True, name="-new")
        self.assertTrue(recs and not any(r["from_cache"] for r in recs))
        self.assertEqual({(r["meta"]["problems"]["count"], r["meta"]["problems"]["rejected"]) for r in recs}, {(2, None)})
        _, off, _ = self.run_eval("ok", on=False, cache=True, name="-new-off")
        self.assertTrue(off and all(r["from_cache"] and "problems" not in r["meta"] for r in off))

    def test_preset_report_variable_never_reaches_the_solver(self):
        """inherit_env・env で HARNESS_PROBLEM_REPORT を渡しても、off と報告を無効にした試行では solver に届かず、on では
        試行ごとの報告先で置き換わる。"""
        planted = str(self.tmp / "planted.jsonl")
        inherit = "inherit_env: [" + ", ".join([*FAKE_VARS, problems.ENV]) + "]\n"
        env = f"env: {{{problems.ENV}: '{{home}}/planted.jsonl'}}\n"
        with mock.patch.dict(os.environ, {problems.ENV: planted}):
            for extra in (inherit, env):
                with self.subTest(extra=extra):
                    self.run_eval("ok", on=False, extra=extra, name=f"-off{len(extra)}")
                    rows = self.prompts()
                    self.assertTrue(rows and all(row["report_env"] is None for row in rows), rows)
                    with mock.patch.object(problems, "_DIR_FD", False):
                        _, recs, _ = self.run_eval("ok", extra=extra, name=f"-disabled{len(extra)}")
                    self.assertTrue(all(r["meta"]["problems"].get("disabled") for r in recs))
                    rows = self.prompts()
                    self.assertTrue(rows and all(row["report_env"] is None for row in rows), rows)
                    _, recs, _ = self.run_eval("ok", extra=extra, name=f"-on{len(extra)}")
                    rows = self.prompts()
                    self.assertTrue(rows)
                    for row in rows:
                        self.assertTrue(row["report_env"].endswith(f"{problems.DIRNAME}{os.sep}{problems.FILENAME}"), row)
                        self.assertIn(row["report_env"], row["prompt"])
                    self.assertEqual({r["meta"]["problems"]["count"] for r in recs}, {2})
        self.assertFalse(Path(planted).exists())

    def test_unsupported_environment_disables_only_the_report(self):
        with mock.patch.object(problems, "_DIR_FD", False):
            _, recs, _ = self.run_eval("ok")
        for r in recs:
            self.assertIn("Unsupported", r["meta"]["problems"]["disabled"])
            self.assertTrue(r["valid"])

    def test_codex_keeps_original_writable_roots_in_every_config_form(self):
        """元の writable_roots（extra_args の -c k=v・-ck=v・--config k=v・--config=k=v）と報告先の両方に書ける
        （偽 Codex が workspace-write を真似る: 最後の writable_roots と --add-dir のフォルダ）。"""
        prof = self.ex / "profiles" / "codex-baseline.yaml"
        key = "sandbox_workspace_write.writable_roots"
        val = '["{home}/scratch"]'
        for i, form in enumerate((["-c", f"{key}={val}"], [f"-c{key}={val}"], ["--config", f"{key}={val}"], [f"--config={key}={val}"])):
            self.profiles(True)
            prof.write_text(prof.read_text(encoding="utf-8") + f"extra_args: {json.dumps(form)}\n", encoding="utf-8")
            (self.tmp / "writable.json").unlink(missing_ok=True)
            out = self.tmp / f"out-roots-{i}"
            with mock.patch.dict(os.environ, {"FAKE_PROBLEM_REPORT": "ok", "FAKE_WRITABLE_PROBE": "1"}):
                code, log = run_cli("run", "--tasks", str(self.ex / "tasks" / "arithmetic-no-skill.yaml"), "--profiles", str(prof),
                                    "--out", str(out), "--no-cache", "--no-llm", "--keep", "all")
            self.assertEqual(code, 0, log)
            self.assertEqual(json.loads((self.tmp / "writable.json").read_text(encoding="utf-8")),
                             {"original": True, "report": True}, form)
            run = sorted(d for d in out.iterdir() if d.is_dir())[-1]
            (r,) = [json.loads(x) for x in (run / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(r["meta"]["problems"]["count"], 2, r["meta"])
            self.assertTrue(r["passed"], r["grader_results"])


@unittest.skipUnless(sys.platform.startswith("linux") and bwrap_problem() is None, "bwrap が使えない")
@unittest.skipUnless(POSIX_FD, "dir_fd でフォルダを固定できない環境")
class ReleaseOnCloseFailure(unittest.TestCase):
    """Runner._execute: 報告のハンドルを閉じるのに失敗しても（EIO）、残りの FD を閉じ、一時ホーム（複製した認証ファイル）を消す。
    試行が例外で終わっていたときは、その例外を閉じる失敗で置き換えない。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="he report close "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        prof = self.tmp / "claude-baseline.yaml"
        prof.write_text((EX / "profiles" / "claude-baseline.yaml").read_text(encoding="utf-8") + "\nproblem_report: true\n",
                        encoding="utf-8")
        self.logs: list[str] = []
        self.r = runner.Runner(load_tasks([str(EX / "tasks" / "arithmetic-no-skill.yaml")]), [load_profile(prof)],
                               runner.RunOptions(llm=False, use_cache=False, log=self.logs.append), self.tmp / "out")
        self.task, self.profile = self.r.pairs[0]

    def execute(self, error: BaseException | None) -> dict:
        """偽の _execute_in（認証ファイルを一時ホームに置き、報告の経路を開き、error を出すか記録を返す）で _execute を走らせる。
        報告先のフォルダのハンドルの close だけが EIO で失敗する。"""
        fake, seen = CloseEIO(set()), {}

        def execute_in(task, profile, trial, key, adapter, tdir, tp):
            auth = tp.config_dir / ".credentials.json"
            auth.write_text('{"accessToken": "x"}', encoding="utf-8")
            runner.Runner._open_report(profile, adapter, tp, {}, [])
            fake.fail.add(tp.report.dir_fd)
            seen.update(home=tp.home, auth=auth, channel=tp.report)
            if error is not None:
                raise error
            return self.r._record(task, profile, trial, key)

        before = fd_count()
        with mock.patch.object(problems, "os", fake), mock.patch.object(self.r, "_execute_in", execute_in):
            try:
                self.r._execute(self.task, self.profile, 0, "k")
            except BaseException as e:
                seen["raised"] = e
        self.assertEqual(fd_count(), before)
        self.assertEqual((seen["channel"].dir_fd, seen["channel"].root_fd), (-1, -1))
        self.assertFalse(seen["auth"].exists())
        self.assertFalse(seen["home"].exists())
        return seen

    def test_close_failure_still_releases_the_home_and_is_raised(self):
        seen = self.execute(None)
        self.assertIsInstance(seen.get("raised"), OSError)
        self.assertEqual(seen["raised"].errno, errno.EIO)

    def test_close_failure_does_not_replace_the_original_error(self):
        for error in (RuntimeError("boom"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                self.logs.clear()
                seen = self.execute(error)
                self.assertIs(seen.get("raised"), error)
                self.assertTrue(any("閉じられません" in x for x in self.logs), self.logs)


class Sandboxed(unittest.TestCase):
    """隔離（sandbox: bwrap）の中から報告先へ書け、試行ルートには書けない。報告は合否・記録に影響しない。"""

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
        p = rep["meta"]["problems"]
        self.assertEqual((p["count"], p["kinds"]), (1, {"missing_file": 1}), rep["meta"])
        self.assertTrue(rep["valid"] and rep["passed"], rep["error"])
        # 試行ルート（problems.jsonl の置き場所）へ書いても、隔離の中の一時領域に消えるだけで、ホストの記録は変わらない
        self.assertNotIn("forged", (Path(rep["trial_dir"]) / problems.OUT_NAME).read_text(encoding="utf-8"))
        # 報告の Bash は通常のツール呼び出しとして記録される（tool_calls はその 1 件だけ多い）。ほかはパスの中のプロファイル名だけが違う
        self.assertEqual(len(rep["tool_calls"]), len(recs["plain"]["tool_calls"]) + 1)
        for k in GRADING[:-4]:
            same = json.dumps(rep[k], sort_keys=True).replace(f"{os.sep}reporter{os.sep}", f"{os.sep}plain{os.sep}")
            self.assertEqual(same, json.dumps(recs["plain"][k], sort_keys=True), k)
        self.assertNotIn("problems", recs["plain"]["meta"])


if __name__ == "__main__":
    unittest.main()
