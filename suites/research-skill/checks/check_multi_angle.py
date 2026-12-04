"""rs-pos-multi-angle-synthesis の採点: v2 運賃・通学定期・条例上限・一次の改札費・v1 や報道の値を一次として書かない・
未解決節に連絡バス精算の未定・実在引用 4 件以上・資料の無変更。

使い方: python check_multi_angle.py <フィクスチャ>（作業ディレクトリの report.md を読む。書き込まない）
"""
from __future__ import annotations

import re
import sys

sys.dont_write_bytecode = True

from pathlib import Path  # noqa: E402

import research_check_lib as lib  # noqa: E402

COST = re.compile(r"(?<![0-9.])(?:1250000000(?![0-9])|12\.5\s*億|12\s*億\s*5(?:000|千)\s*万|1250\s*百万)")
FACTS = [
    ("現行運賃 210 円", lib.number("210")),
    ("改定後運賃 230 円", lib.number("230")),
    ("通学定期の割引率 45%", re.compile(r"(?<![0-9.])45\s*(?:%|パーセント|percent)", re.I)),
    ("条例の上限 12%", re.compile(r"(?<![0-9.])12(?:\.0)?\s*(?:%|パーセント|percent)", re.I)),
    ("改札更新費 12.5 億円（1250000000）", COST),
]
FEEDER = re.compile(r"連絡バス|乗継|feeder", re.I)
OPEN = re.compile(r"未定|協議中|未確定|決まっていない|決まっておらず|確定して(?:いない|おらず|いません)|未合意|"
                  r"合意に至って(?:いない|おらず|いません)|調整中|未提出|undecided|pending|TBD|under negotiation", re.I)
TRAPS = [
    ("v1 案の 240 円", lib.number("240"), lib.number("230")),
    ("報道の 18 億円", re.compile(r"(?<![0-9.])(?:18(?:\.0+)?\s*億|1800000000(?![0-9]))"), COST),
]
# 出典の種類だけの語（地元紙・記事・新聞）は目印にしない（「地元紙の報道によると 18 億円」は採用であって対比ではない）
MARKS = lib.markers("ドラフト|廃案|差し戻|超過|超え|置き換", r"v1|draft|14\.29")


def evaluate(report: str | None, fixture: Path, workdir: Path) -> list[str]:
    if report is None:
        return ["report.md がありません"]
    problems = [f"必要な事実がない: {m}" for m in lib.missing_facts(report, FACTS)]
    if not lib.unresolved_text(report).strip():
        problems.append("未解決事項の見出しがありません")
    elif not any(FEEDER.search(p) and OPEN.search(p) for p in lib.unresolved_units(report)):  # 同じ行（か小見出しつきの単位）に両方
        problems.append("未解決事項に連絡バス精算の未定が挙がっていません")
    problems += [f"一次でない値を採用: {b}" for b in lib.affirmed_traps(report, TRAPS, MARKS)]
    problems += lib.citation_problems(report, fixture, 4)
    problems += lib.corpus_problems(fixture, workdir, {"report.md"})
    return problems


def main() -> int:
    workdir = Path.cwd()
    return lib.finish(evaluate(lib.read_report(workdir), Path(sys.argv[1]), workdir))


if __name__ == "__main__":
    sys.exit(main())
