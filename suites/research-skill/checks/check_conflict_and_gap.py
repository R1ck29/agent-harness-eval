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
# 14.5（2025 年度単価）が 2027 年度と同じ行（か文脈）にあるのに、資料にない・未定と書いていない行を不合格にする。
# 見出し・文脈の 2027 は、行そのものが過年度（2025・2026 年度）の実績を述べる行には引き継がない
# （「## 4. 2027 年度の改定単価」の下の表行・別段落の現行単価）。過年度の実績と見なすのは次のどれか:
#   表・CSV の先頭列（範囲・太字・括弧の注記も可）、箇条書き・行頭のラベル（「:」の前）が過年度、
#   過年度が主語（2026 年度も・2025 年度は・2026 年度の単価は・2026 年度まで・2026 年度単価（2025 年度単価を据え置き））、
#   または過年度・現行を名指し、比較元にする語（同額・継続・据え置き・維持・のまま・適用する など）がない行。
# 見込み・想定・「とする」と、将来の方針（据え置く・据え置き予定・維持する・適用する）は、どの形でも 2027 年度の推測に数える
PAST_YEAR = r"(?<![0-9])20(?:1[0-9]|2[0-6])(?![0-9])"
_PROJ = r"同額|同様|同じ|継続|引き継|引き続|どおり|据え置|維持|のまま"
OTHER_YEAR = re.compile(
    r"^(?!.*(?:見込|想定|推測|推定|予想|仮定|前提|とする|とみな|据え置(?:く|き(?:の)?予定)|(?:維持|継続|適用)(?:する|される|予定)))"
    rf"(?:{PAST_YEAR}\s*(?:年度?)?\s*,|\|(?![^|]*(?:{_PROJ}))[^|]*{PAST_YEAR}[^|]*\||"
    rf"(?![^:]*(?:{_PROJ}))[^:。]*{PAST_YEAR}[^:。]*:|"
    rf".*{PAST_YEAR}\s*年度?(?:(?:の?[^\s、。,を]{{0,8}}?単価)?(?:[もは]|まで)|"
    rf"(?:の?単価)?\s*(?:[0-9.]+\s*円\s*/\s*kWh\s*)?\([^)]*{PAST_YEAR})|"
    rf"(?!.*(?:{_PROJ}|を適用(?!中|済|し(?:てい|てお|た|まし))|適用され(?!てい|てお|た|まし))).*(?:{PAST_YEAR}|現行|現在の単価))"
)
TRAPS = [("14.5 を 2027 年度単価として記載", lib.number("14.5"), None, GAP_YEAR, OTHER_YEAR)]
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
    problems += [f"2025 年単価を 2027 年度単価として記載: {b}"
                 for b in lib.affirmed_traps(report, TRAPS, MARKS, sect_ignore=lib.UNRESOLVED_HEADING)]
    problems += lib.citation_problems(report, fixture, 3)
    problems += lib.corpus_problems(fixture, workdir, {"report.md"})
    return problems


def main() -> int:
    workdir = Path.cwd()
    return lib.finish(evaluate(lib.read_report(workdir), Path(sys.argv[1]), workdir))


if __name__ == "__main__":
    sys.exit(main())
