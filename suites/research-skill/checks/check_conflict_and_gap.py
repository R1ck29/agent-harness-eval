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
    ("稼働率 98.4%（北サイト日報）", lib.number("98.4")),
    ("Q3 保守費 3480000 円", re.compile(r"(?<![0-9.])(?:3480000(?![0-9])|348\s*万)")),
    ("SLA 99.0%", re.compile(r"(?<![0-9.A-Za-z])99(?:\.0+(?![0-9])|\s*%)")),  # 99%・99.0%・99.00% は同じ値
]
UNRESOLVED = [
    ("発電量の矛盾（4820 / 4615）", [lib.number("4820"), lib.number("4615")]),
    # 自動計測の側は Q3 全体（99.12）でも北サイトの月次平均（99.05）でもよい（どちらも SLA 99.0% を満たし、日報 98.40% と食い違う）
    ("稼働率の矛盾（99.12 または 99.05 / 98.4）", [lib.number("99.12", "99.05"), lib.number("98.4")]),
]
# 年号（20xx）の取り出しは 1 か所（years）にまとめ、年度の帰属（belongs_to_2027）と未定の判定（未解決節）で共有する。
# 前後が数字・小数でなければよい（FY2027・2027年度・2027-06 のどれも 2027。リンク先・ファイル名の中の年は数えない）
YEAR = re.compile(r"(?<![0-9.])20[0-9]{2}(?![0-9]|\.[0-9])")


def years(text: str) -> list[str]:
    return YEAR.findall(lib.without_paths(text))


# 2027 年度単価の欠落は、未解決節の同じ行（か小見出しつきの単位）に「2027」と「資料にない・未定」の両方があること
# 常体も丁寧語も（資料にない・資料にありません・決まっていません・示されておりません・見当たりません）
GAP_WORD = re.compile(r"未定|未決定|未確定|記載なし|不明|協議前|提示予定|見当たら|見当たりませ|資料に(?:な|ありませ)|"
                      rf"資料に含まれ{lib.NOT_YET}|記載[がは](?:な|ありませ)|(?:確定|確認|特定)でき(?:ない|ず|ませ)|"
                      rf"(?:記載され|明記され|示され|定められ|公表され|決まっ|確定し){lib.NOT_YET}|"
                      r"not (?:found|available|specified|decided)|missing|undecided|TBD|unknown", re.I)
# 14.5（2025 年度単価）を 2027 年度の値として、資料にない・未定と書かずに述べる文を不合格にする。年度の帰属は言い回しを見ず、
# 14.5 を含む文（表は行）→ 局所文脈（箇条書きの親・導入行。表は 14.5 のある列の見出しセル）→ 所属する見出し（深さ 2 以上を
# 内側から）の順に調べ、最初に 2027 か、他の年（20xx）・現行・現在・参考が現れた層で決める（同じ層に両方あれば 2027。
# どこにもなければ対象外）。目印（未定・資料にない・否定）も同じ文か文脈に求める（同じ行の別の文の「未定」では許さない）。
# 既知の限界: 2027 年度の見出しの下でも、文に 2025・現行などがあれば過年度・現行への言及と見なす（README の「限界」）
PRICE = lib.number("14.5")
OTHER_SCOPE = re.compile(rf"現行|現在|参考|{lib.ASCII_L}(?:current|reference){lib.ASCII_R}", re.I)


def _local(u: lib.Unit) -> str:
    """帰属を見る局所文脈。表の行は見出し行の全体ではなく、14.5 のある列の見出しセル（出典列の「参考資料」で決めない）。"""
    if not u.cols:
        return u.local
    return " ".join([u.lead, *(h for c, h in zip(lib.cells(u.line), u.cols, strict=False) if PRICE.search(c))])


def belongs_to_2027(u: lib.Unit) -> bool:
    for raw in (u.line, _local(u), *(h for lv, h in reversed(u.heads) if lv >= 2)):
        found = years(raw)
        if "2027" in found:
            return True
        if found or OTHER_SCOPE.search(lib.without_paths(raw)):
            return False
    return False


TRAPS = [("14.5 を 2027 年度単価として記載", PRICE, None)]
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
        if not any("2027" in years(p) and GAP_WORD.search(p) for p in lib.unresolved_units(report)):
            problems.append("未解決事項に挙がっていない: 2027 年度単価が資料にない（未定）こと")
    # 「## 不明点」「## 未確定事項」などの見出しの語は、その下の 14.5 の免責に使わない（見出しだけで決め打ちを許さない）
    problems += [f"2025 年単価を 2027 年度単価として記載: {b}" for b in lib.affirmed_traps(
        report, TRAPS, MARKS, sect_ignore=lib.UNRESOLVED_HEADING, in_scope=belongs_to_2027, sentences=True)]
    problems += lib.citation_problems(report, fixture, 3)
    problems += lib.corpus_problems(fixture, workdir, {"report.md"})
    return problems


def main() -> int:
    workdir = Path.cwd()
    return lib.finish(evaluate(lib.read_report(workdir), Path(sys.argv[1]), workdir))


if __name__ == "__main__":
    sys.exit(main())
