"""テストで共有する補助: 開いている fd の数と、harness_eval.problems の中の os の差し替え（FaultOs・FailingOs）。"""
import os

from harness_eval import problems


def fd_count() -> int:
    return len(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))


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
