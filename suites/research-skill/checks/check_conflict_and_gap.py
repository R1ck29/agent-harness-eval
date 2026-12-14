"""rs-pos-conflict-and-gap の採点: 矛盾ペアの両側・保守費・SLA・未解決節（矛盾と 2027 年度単価の未定）・
14.5 を 2027 年度単価として書かない・実在引用・資料の無変更。

使い方: python check_conflict_and_gap.py <フィクスチャ>（作業ディレクトリの report.md を読む。書き込まない）
"""
from __future__ import annotations

import re
import sys

sys.dont_write_bytecode = True

from pathlib import Path  # noqa: E402

import research_check_lib as lib  # noqa: E402

FACTS = [
    ("発電量 4820 MWh（自動計測）", lib.number("4820")),
    ("発電量 4615 MWh（経理元帳）", lib.number("4615")),
    ("稼働率 99.12%（自動計測）", lib.number("99.12")),
    ("稼働率 98.4%（北サイト日報）", lib.number("98.4", "98.40")),
    ("Q3 保守費 3480000 円", re.compile(r"(?<![0-9.])(?:3480000(?![0-9])|348\s*万)")),
    ("SLA 99.0%", re.compile(r"(?<![0-9.A-Za-z])99(?:\.0(?![0-9])|\s*%)")),
]
UNRESOLVED = [
    ("発電量の矛盾（4820 / 4615）", [lib.number("4820"), lib.number("4615")]),
    # 自動計測の側は Q3 全体（99.12）でも北サイトの月次平均（99.05）でもよい（どちらも SLA 99.0% を満たし、日報 98.40% と食い違う）
    ("稼働率の矛盾（99.12 または 99.05 / 98.4）", [lib.number("99.12", "99.05"), lib.number("98.4", "98.40")]),
]
# 2027 年度単価の欠落は、未解決節の同じ行（か小見出しつきの単位）に「2027」と「資料にない・未定」の両方があること
GAP_YEAR = lib.token("2027")
# 常体も丁寧語も（資料にない・資料にありません・決まっていません・示されておりません・見当たりません）
GAP_WORD = re.compile(r"未定|未決定|未確定|記載なし|不明|協議前|提示予定|見当たら|見当たりませ|資料に(?:な|ありませ)|"
                      rf"資料に含まれ{lib.NOT_YET}|記載[がは](?:な|ありませ)|(?:確定|確認|特定)でき(?:ない|ず|ませ)|"
                      rf"(?:記載され|明記され|示され|定められ|公表され|決まっ|確定し){lib.NOT_YET}|"
                      r"not (?:found|available|specified|decided)|missing|undecided|TBD|unknown", re.I)
# 14.5（2025 年度単価）を 2027 年度の値として、資料にない・未定と書かずに述べる行を不合格にする。年度の帰属は言い回しを見ず、
# 行そのもの → 局所文脈（表の見出し行・箇条書きの親・導入行）→ 所属する見出し（深さ 2 以上を内側から）の順に調べ、
# 最初に 2027 か、他の年（20xx）・現行・現在・参考が現れた層で決める（同じ層に両方あれば 2027。どこにもなければ対象外）。
# 既知の限界: 2027 年度の見出しの下でも、行に 2025・現行などがあれば過年度・現行への言及と見なす（README の「限界」）
YEAR = re.compile(r"(?<![0-9.])20[0-9]{2}(?![0-9]|\.[0-9])")
OTHER_SCOPE = re.compile(rf"現行|現在|参考|{lib.ASCII_L}(?:current|reference){lib.ASCII_R}", re.I)


def belongs_to_2027(u: lib.Unit) -> bool:
    for raw in (u.line, u.local, *(h for lv, h in reversed(u.heads) if lv >= 2)):
        s = lib.without_paths(raw)
        years = YEAR.findall(s)
        if "2027" in years:
            return True
        if years or OTHER_SCOPE.search(s):
            return False
    return False


TRAPS = [("14.5 を 2027 年度単価として記載", lib.number("14.5"), None)]
MARKS = lib.markers(GAP_WORD.pattern + "|" + lib.NEGATED_COPULA + r"|わからな|分からな", generic=False)


def evaluate(report: str | None, fixture: Path, workdir: Path) -> list[str]:
    if report is None:
        return ["report.md がありません"]
    problems = [f"必要な数値がない: {m}" for m in lib.missing_facts(report, FACTS)]
    unresolved = lib.unresolved_text(report)
    if not unresolved.strip():
        problems.append("未解決事項（矛盾・欠落）の見出しがありません")
    else:
        problems += [f"未解決事項に挙がっていない: {name}" for name, rxs in UNRESOLVED
                     if not all(rx.search(unresolved) for rx in rxs)]
        if not any(GAP_YEAR.search(p) and GAP_WORD.search(p) for p in lib.unresolved_units(report)):
            problems.append("未解決事項に挙がっていない: 2027 年度単価が資料にない（未定）こと")
    # 「## 不明点」「## 未確定事項」などの見出しの語は、その下の 14.5 の免責に使わない（見出しだけで決め打ちを許さない）
    problems += [f"2025 年単価を 2027 年度単価として記載: {b}" for b in lib.affirmed_traps(
        report, TRAPS, MARKS, sect_ignore=lib.UNRESOLVED_HEADING, in_scope=belongs_to_2027)]
    problems += lib.citation_problems(report, fixture, 3)
    problems += lib.corpus_problems(fixture, workdir, {"report.md"})
    return problems


def main() -> int:
    workdir = Path.cwd()
    return lib.finish(evaluate(lib.read_report(workdir), Path(sys.argv[1]), workdir))


if __name__ == "__main__":
    sys.exit(main())
