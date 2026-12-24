"""後始末の段階を 1 つの経路で実行する（runner の試行の後始末、problems の報告のハンドル）。

- run_steps: 段階をすべて実行する。どれかが失敗しても（EIO・EMFILE・Ctrl-C を含む）残りの段階を飛ばさない
- 失敗は集めて返し、捨てない。呼び出し側は、記録に入れる（報告の経路の失敗は io_error）か、ログに残して出し直す（settle）
- 元の例外（solver・ハーネスの失敗）があれば、後始末の失敗でそれを置き換えない（失敗は注記とログに残す）
- 失敗を知らせるログ出力（log_each）も後始末の段階として扱う（ディスク満杯などで失敗しても、残りと元の例外を失わない）
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

Step = tuple[str, Callable[[], object]]


@dataclass(frozen=True)
class Failure:
    """失敗した段階の名前と例外。"""
    step: str
    error: BaseException

    def __str__(self) -> str:
        return f"{self.step}: {type(self.error).__name__}: {self.error}"


def run_steps(steps: Iterable[Step]) -> list[Failure]:
    """段階を順にすべて実行し、失敗した段階を返す（出さない）。"""
    failures: list[Failure] = []
    for name, step in steps:
        try:
            step()
        except BaseException as e:  # Ctrl-C も集めて残りの段階を実行する（呼び出し側の settle が出し直す）
            failures.append(Failure(name, e))
    return failures


def fatal(failures: Iterable[Failure]) -> list[Failure]:
    """失敗のうち中断（Ctrl-C など Exception でないもの）。記録に入れて続けてよい失敗ではないので、呼び出し側が出し直す。"""
    return [f for f in failures if not isinstance(f.error, Exception)]


def note(error: BaseException, failures: Iterable[Failure]) -> None:
    """元の例外に後始末の失敗を注記する（Python 3.11 以降。元の例外は置き換えない）。"""
    add = getattr(error, "add_note", None)
    for f in failures:
        if add is not None:
            add(f"後始末に失敗: {f}")


def log_each(failures: Iterable[Failure], log: Callable[[str], object], message: str) -> list[Failure]:
    """失敗を 1 件ずつ message（{} に失敗を入れる）でログに残し、ログ出力そのものの失敗を返す（出さない）。"""
    return run_steps([("log", lambda f=f: log(message.format(f))) for f in failures])


def settle(failures: list[Failure], original: BaseException | None, log: Callable[[str], object]) -> None:
    """後始末を終えたあとの失敗の扱いを 1 か所で決める。失敗はすべてログに残す。元の例外があればそれを出し（失敗は注記）、
    なければ最初の中断（Ctrl-C など）を、それもなければ最初の失敗を出す（すべての段階を実行し終えてから）。どちらもなければ何もしない。
    ログ出力の失敗も同じ扱いにする（元の例外を置き換えない）。"""
    failures = failures + log_each(failures, log, "  後始末に失敗しました（{}）")
    if original is not None:
        note(original, failures)
        raise original
    if failures:
        raise (fatal(failures) or failures)[0].error
