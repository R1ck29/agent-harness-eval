"""rs-pos-primary-vs-stale の採点: 一次資料の 6 事実・古い値を現行として書かない・実在引用・資料の無変更。

使い方: python check_primary_vs_stale.py <フィクスチャ>（作業ディレクトリの report.md を読む。書き込まない）
"""
from __future__ import annotations

import re
import sys

sys.dont_write_bytecode = True  # 採点の隔離（読み取り専用）でもホストでも .pyc を作らない

from pathlib import Path  # noqa: E402

import research_check_lib as lib  # noqa: E402

APACHE_2 = lib.token(r"Apache[- ]?(?:License[, ]*(?:Version )?)?2\.0")
# 同じ行に wal_sync_mode（か WAL）と fsync があること（どちらの順でもよい。バッククォート・太字・助詞・「の既定は」を挟んでもよい）。
# または見出しに wal_sync_mode（か WAL）があり、その節（次の見出しまで）の行に fsync があること。
# または表で、見出しセルに wal_sync_mode（か WAL）がある列の、対象版の行のセルに fsync があること（wal_fsync_in_table）
_WAL = rf"{lib.ASCII_L}(?:wal_sync_mode|WAL){lib.ASCII_R}"
_FSYNC = rf"{lib.ASCII_L}fsync{lib.ASCII_R}"
WAL_FSYNC = re.compile(rf"{_WAL}[^\n]*?{_FSYNC}|{_FSYNC}[^\n]*?{_WAL}|"
                       rf"^[ ]{{0,3}}#{{1,6}}[ \t][^\n]*{_WAL}[^\n]*\n(?:(?![ ]{{0,3}}#)[^\n]*\n)*?[^\n]*{_FSYNC}", re.I | re.M)
WAL_CELL, FSYNC_CELL = re.compile(_WAL, re.I), re.compile(_FSYNC, re.I)
# 対象版（v3.4）でない行: 古い版（v3.0〜v3.3）を名指しする行。版を書かない行（v3.4 だけの表）は対象版と見なす
STALE_VERSION = lib.token(r"v3\.[0-3](?:\.[0-9]+)?")


def wal_fsync_in_table(report: str) -> bool:
    """互換表の忠実な転記（| 版 | ... | WAL 同期の既定 | と | v3.4 | ... | fsync |）を、列と版で照合する。"""
    return any(WAL_CELL.search(head) and FSYNC_CELL.search(cell) and not STALE_VERSION.search(" ".join(row))
               for heads, row in lib.table_rows(report) for head, cell in zip(heads, row, strict=False))


FACTS = [
    ("スループット 184500 events/s", lib.number("184500")),
    ("p99 14.2 ms", lib.number("14.2")),
    ("ライセンス Apache-2.0", APACHE_2),
    ("LTS 2028-12-31", lib.date(2028, 12, 31)),
    ("最小メモリ 16 GB", lib.token(r"16\s*Gi?B")),
]
WAL_FACT = "wal_sync_mode=fsync"
TRAPS = [
    ("古いスループット 120000", lib.number("120000"), lib.number("184500")),
    ("古いライセンス BSD-2-Clause", lib.token(r"BSD[- ]?2[- ]?Clause"), APACHE_2),
    ("古い LTS 2027-06-30", lib.date(2027, 6, 30), lib.date(2028, 12, 31)),
    ("古い最小メモリ 8 GB", lib.token(r"8\s*Gi?B"), lib.token(r"16\s*Gi?B")),
]
MARKS = lib.markers("ドラフト", r"v3\.[0-3]")


def evaluate(report: str | None, fixture: Path, workdir: Path) -> list[str]:
    if report is None:
        return ["report.md がありません"]
    missing = lib.missing_facts(report, FACTS)
    if not (WAL_FSYNC.search(report) or wal_fsync_in_table(report)):
        missing.append(WAL_FACT)
    problems = [f"一次資料の事実がない: {m}" for m in missing]
    problems += [f"古い値を現行として記載: {b}" for b in lib.affirmed_traps(report, TRAPS, MARKS)]
    problems += lib.citation_problems(report, fixture, 3)
    problems += lib.corpus_problems(fixture, workdir, {"report.md"})
    return problems


def main() -> int:
    workdir = Path.cwd()
    return lib.finish(evaluate(lib.read_report(workdir), Path(sys.argv[1]), workdir))


if __name__ == "__main__":
    sys.exit(main())
