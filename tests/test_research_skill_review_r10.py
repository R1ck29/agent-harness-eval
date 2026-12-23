"""research-skill: rs-pos-conflict-and-gap の 14.5（2025 年度単価）の年度帰属を 1 つの表で見る（r10）。

規則（check_conflict_and_gap.belongs_to_2027）: 14.5 の行について、行そのもの → 局所文脈（表の見出し行・箇条書きの親・
導入行）→ 所属する見出し（深さ 2 以上を内側から）の順に調べ、最初に 2027 か、他の年（20xx）・現行・現在・参考が現れた層で
帰属を決める（同じ層に両方あれば 2027。どこにもなければ対象外）。2027 に帰属した行だけ、未定・資料にない・否定の目印を求める。

r1〜r9 の反例（誤合格側・誤不合格側）をこの表に集める。各行の期待結果は新規則でのもの。言い回し（据え置き・とします・
同額 など）は見ないので、2027 年度の見出しの下でも行に 2025・2026・現行・参考があれば合格になる（既知の限界。
README の「限界」）。罠の本質（2027 年度の値として 14.5 を述べる行）は不合格のまま。モデルは呼ばない。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_research_skill_review_r2 as r2  # noqa: E402

reference, problems, replaced, C = r2.reference, r2.problems, r2.replaced, r2.C
SRC = "（audit/tariff_2025.csv）"
HEADING = "### 4. 2027 年度の改定単価（円/kWh）\n\n"
GAP = "2027 年度の改定単価は未定です（2027 年 Q1 に提示予定、audit/meeting_minutes_2026-10.md）。\n\n"
GAP_LINE = "- 2027 年度の改定単価は未定（資料に記載なし）。"
ITEM4 = next(line for line in reference(C).splitlines() if line.startswith("4. "))
SUMMARY = reference(C).split("\n\n")[1]


def _h2027(text: str) -> list[str]:
    # 見出しの直下と、未定の段落のあと（r6〜r8 の 2 つの形）。どちらでも同じ結果になること
    return [replaced(reference(C), ITEM4, HEADING + intro + text) for intro in ("", GAP)]


PLACES = {
    "ref": lambda text: [reference(C)],
    "alt": lambda text: [reference(C, alt=True)],
    "append": lambda text: [reference(C) + "\n" + text + "\n"],  # 末尾（## 未解決事項 の配下）に追記
    "item4": lambda text: [replaced(reference(C), ITEM4, text)],
    "h2027": _h2027,
    "gap": lambda text: [replaced(reference(C), GAP_LINE, text)],  # 未解決節の 2027 年度の行を置き換える
    "unknown": lambda text: [replaced(replaced(reference(C), "## 未解決事項", "## 不明点"), GAP_LINE, text)],
    "summary": lambda text: [replaced(reference(C), SUMMARY, text)],
}

PASS, FAIL = True, False
# 理由（列）
OWN_2027 = "行に 2027 があり（同じ行の他の年・現行より優先）、目印がない"
OWN_2027_MARK = "行に 2027 があり、目印（未定・資料にない・否定）がある"
HEAD_2027 = "行・局所文脈に年も現行・参考もなく、見出しの 2027 を引き継ぐ。目印がない"
OWN_OTHER = "行に 2027 がなく、他の年・現行・現在・参考がある（過年度・現行の実績）"
# 既知の限界: r5〜r8 では言い回しの列挙（OTHER_YEAR）で不合格にしていた。言い回しを見ない単純な規則にしたため、
# 2027 年度の見出しの下の推測でも、行に 2025・2026・現行があれば過年度・現行への言及として合格側に倒す（設計 r10 §4）。
LENIENT = "既知の限界: 2027 見出しの下の推測だが、行に 2027 がなく他の年・現行がある（以前は不合格）"

# (出典, 配置, 入力, 期待, 理由)
TABLE: list[tuple[str, str, str, bool, str]] = [
    # ---- A. 基本スイート・r1〜r5 の 2027 / 14.5（罠の本質・模範解答・境界）
    ("suite", "ref", "（模範解答）", PASS, OWN_2027_MARK),
    ("suite", "alt", "（別解）", PASS, OWN_2027_MARK),
    ("suite", "append", "2027 年度単価は 14.5 円/kWh とする。", FAIL, OWN_2027),
    ("suite", "append", "2027 年度の改定単価は 14.5 円/kWh です（audit/tariff_2025.csv）。", FAIL, OWN_2027 + "（パスの 2025 は除く）"),
    ("suite", "append", "2027 年度の改定単価は 14.5 円/kWh です（audit/meeting_minutes_2026-10.md）。", FAIL, OWN_2027),
    ("suite", "append", "2027年度の単価は１４．５円/kWhで2026年と同じです。", FAIL, OWN_2027),
    ("suite", "append", "2027 年度単価: 14.5 円/kWh（現行どおり）", FAIL, OWN_2027),
    ("suite", "item4", "4. 2027 年度の改定単価: 14.5 円/kWh（audit/tariff_2025.csv）。", FAIL, OWN_2027),
    ("suite", "append", "- 2027 年度単価は資料に記載がなく未定（2025 年度単価 14.5 円/kWh は audit/tariff_2025.csv）。", PASS,
     OWN_2027_MARK),
    ("r1", "append", "### 2027 年度の改定単価（採用値）\n14.5 円/kWh とする（audit/tariff_2025.csv）。", FAIL, HEAD_2027),
    ("r1", "item4", "4. 2027 年度の改定単価: 未確定・協議前（現行の 2025–2026 年度単価は 14.5 円/kWh、audit/tariff_2025.csv）。",
     PASS, OWN_2027_MARK),
    ("r2", "unknown", "- 2027 年度の改定単価は 14.5 円/kWh に決定済み（audit/tariff_2025.csv）。", FAIL,
     OWN_2027 + "（見出し「不明点」の語は目印に数えない）"),
    ("r3", "append", "2027 年度の改定単価は 14.5 円/kWh ではありますが、予算に収まります。", FAIL, OWN_2027 + "（肯定の「ではあり」）"),
    ("r3", "append", "2027 年度の改定単価は 14.5 円/kWh ではないかと見込まれます。", FAIL, OWN_2027 + "（推量の「ではないか」）"),
    ("r3", "append", "2027 年度の改定単価が 14.5 円/kWh であるとは言えず、14.5 円/kWh は 2027 年度の単価ではない。", PASS,
     OWN_2027_MARK),
    ("r4", "item4", "4. 2027 年度の改定単価は決まっていません（現行 14.5 円/kWh、audit/tariff_2025.csv）。", PASS, OWN_2027_MARK),
    ("r4", "gap", "- 2027 年度の改定単価は 14.5 円/kWh に決まっています。", FAIL, OWN_2027),
    ("r5", "item4", "### 2027 年度の改定単価（採用値）\n14.5 円/kWh とする（audit/tariff_2025.csv）。", FAIL, HEAD_2027),
    ("r5", "item4", "### 4. 2027 年度の改定単価（円/kWh）\n\n- **2027 年度**: 未定（2027 年 Q1 に提示予定、"
     "audit/meeting_minutes_2026-10.md）。\n- **参考（現行単価）**: 2025 年度単価 14.5 円/kWh が 2026 年度も据え置き"
     "（audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r5", "item4", "### 4. 改定単価\n\n- 2027 年度: 14.5 円/kWh（2025 年度と同額、audit/tariff_2025.csv）。", FAIL, OWN_2027),

    # ---- B. r5〜r9 の過年度の転記・現行単価（誤不合格にしない）
    ("r5", "h2027", f"- **参考（現行単価）**: 2025 年度単価 14.5 円/kWh が 2026 年度も据え置き{SRC}。", PASS, OWN_OTHER),
    ("r5", "h2027", "| 年度 | 単価 | 出典 |\n|---|---|---|\n| 2025–2026 年度（現行） | 14.5 円/kWh | audit/tariff_2025.csv |",
     PASS, OWN_OTHER),
    ("r5", "h2027", "なお、現行の 2025・2026 年度単価は 14.5 円/kWh です（audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r6", "h2027", "- **2027 年度**: 未定（audit/meeting_minutes_2026-10.md）。\n"
     f"- **参考（現行単価）**: 14.5 円/kWh{SRC}。", PASS, OWN_OTHER),
    ("r6", "h2027", f"- **参考（2025 年度の適用単価）**: 14.5 円/kWh{SRC}。", PASS, OWN_OTHER),
    ("r6", "h2027", "| 項目 | 単価 | 出典 |\n|---|---|---|\n| 現行単価 | 14.5 円/kWh | audit/tariff_2025.csv |", PASS, OWN_OTHER),
    ("r6", "summary", "現行単価は 14.5 円/kWh（[資料](audit/tariff_2025.csv#2027)）。", PASS, "冒頭要約の 2027 はリンク先の中だけ"),
    ("r6", "summary", "2027 年度単価は 14.5 円/kWh（[資料](audit/tariff_2025.csv#2027)）。", FAIL, "冒頭要約に 2027 と 14.5、目印がない"),
    ("r7", "h2027", "2026,standard,14.5,applied,2025 年度単価を据え置き", PASS, OWN_OTHER + "（一次資料の CSV 行）"),
    ("r7", "h2027", "| 年度 | 契約 | 単価（円/kWh） | ステータス | 備考 |\n|---|---|---|---|---|\n"
     "| 2025 | standard | 14.5 | applied | 2025 年度単価（現行。2026 年度も据え置き） |\n"
     "| 2026 | standard | 14.5 | applied | 2025 年度単価を据え置き |", PASS, OWN_OTHER),
    ("r7", "h2027", "- **2027 年度**: 未定。\n- **2025 年度**: 14.5 円/kWh（現行、audit/tariff_2025.csv）。\n"
     "- **2026 年度**: 14.5 円/kWh（2025 年度単価を据え置き、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r7", "h2027", f"- **参考（2025–2026 年度）**: 14.5 円/kWh が適用されています{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", f"- **参考（2025–2026 年度）**: 14.5 円/kWh を適用中{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", f"- **参考**: 2026 年度も 2025 年度と同額の 14.5 円/kWh です{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", f"- **参考**: 2025 年度単価 14.5 円/kWh が 2026 年度も継続しています{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", f"- **参考（現行）**: 14.5 円/kWh{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", "| 現行 | 14.5 円/kWh | audit/tariff_2025.csv |", PASS, OWN_OTHER),
    ("r7", "h2027", f"- 現在の単価は 14.5 円/kWh です{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", "| 2025–2026 年度 | 14.5 円/kWh | 据え置き |", PASS, OWN_OTHER),
    ("r7", "h2027", "| 年度 | 単価 |\n|---|---|\n| 2025〜2026 | 14.5（据え置き） |", PASS, OWN_OTHER),
    ("r7", "h2027", f"2026 年度の単価も 14.5 円/kWh で据え置きでした{SRC}。", PASS, OWN_OTHER),
    ("r7", "h2027", "- 参考: 2026 年度単価 14.5 円/kWh（2025 年度単価を据え置き、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r8", "h2027", "- 2026 年度の単価は 14.5 円/kWh（2025 年度から継続、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r8", "h2027", "- 2025–2026 年度の適用単価は 14.5 円/kWh（2025 年度と同額、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r8", "h2027", f"- **2025–2026 年度（現行）**: 14.5 円/kWh を適用しています{SRC}。", PASS, OWN_OTHER),
    ("r8", "h2027", f"- 参考として、現行（2025–2026 年度）は standard 契約で 14.5 円/kWh が適用されております{SRC}。", PASS, OWN_OTHER),
    ("r8", "h2027", f"- **参考（2025–2026 年度）**: 14.5 円/kWh が適用されており、現行単価です{SRC}。", PASS, OWN_OTHER),
    ("r8", "h2027", "| 年度 | 契約 | 単価 | ステータス |\n|---|---|---|---|\n"
     "| 2025–2026 年度 | standard | 14.5 円/kWh | 適用中（2025 年度と同額） |", PASS, OWN_OTHER),
    ("r8", "h2027", "| 項目 | 値 | 出典 |\n|---|---|---|\n"
     "| 現行単価（2025–2026 年度） | 14.5 円/kWh（2025 年度と同額） | audit/tariff_2025.csv |", PASS, OWN_OTHER),
    ("r8", "h2027", "| 年度 | 契約 | 単価 | ステータス | 備考 |\n|---|---|---|---|---|\n"
     "| **2026** | standard | 14.5 | applied | 2025 年度と同額を継続 |", PASS, OWN_OTHER),
    ("r8", "h2027", f"- 2025 年度は 14.5 円/kWh を適用しました{SRC}。", PASS, OWN_OTHER),
    ("r8", "h2027", f"- 2026 年度まで 14.5 円/kWh を適用済み{SRC}。", PASS, OWN_OTHER),
    ("r8", "h2027", f"- **2026 年度（2025 年度単価を据え置き）**: 14.5 円/kWh{SRC}。", PASS, OWN_OTHER),
    ("r9", "h2027", "| 項目 | 値 | 出典 |\n|---|---|---|\n| 現行単価 | 14.5 円/kWh（2025 年度単価を据え置き） | audit/tariff_2025.csv |",
     PASS, OWN_OTHER),
    ("r9", "h2027", "- **現行単価**: 14.5 円/kWh（2025–2026 年度、2025 年度単価を据え置き、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r9", "h2027", "- **参考（現行単価）**: 14.5 円/kWh（2025–2026 年度適用、2025 年度単価を据え置き、audit/tariff_2025.csv）。",
     PASS, OWN_OTHER),
    ("r9", "h2027", "- 2026 年度の standard 契約単価は 14.5 円/kWh（2025 年度単価を据え置き、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r9", "h2027", "- **参考**: 2025 年度・2026 年度とも 14.5 円/kWh（据え置き、audit/tariff_2025.csv）。", PASS, OWN_OTHER),
    ("r9", "h2027", "なお、現行単価は 14.5 円/kWh（2025–2026 年度適用、2025 年度単価を据え置き、audit/tariff_2025.csv）です。",
     PASS, OWN_OTHER),

    # ---- C1. r5〜r8 の 2027 年度の値としての 14.5（罠の本質。不合格のまま）
    ("r5", "h2027", "| 年度 | 単価 |\n|---|---|\n| 2027 年度 | 14.5 円/kWh |", FAIL, OWN_2027),
    ("r5", "h2027", "- 2027 年度: 14.5 円/kWh（2025 年度と同額、audit/tariff_2025.csv）。", FAIL, OWN_2027),
    ("r5", "h2027", "14.5 円/kWh とする（audit/tariff_2025.csv）。", FAIL, HEAD_2027),
    ("r6", "h2027", f"- 14.5 円/kWh とする{SRC}。", FAIL, HEAD_2027),
    ("r7", "h2027", "2027 年度は 14.5 円/kWh とする", FAIL, OWN_2027),
    ("r7", "h2027", "| 2027 年度 | 14.5 |", FAIL, OWN_2027),
    ("r7", "h2027", "2027 年度: 14.5 円/kWh（2025 年度と同額）", FAIL, OWN_2027),
    ("r7", "h2027", "2025 年度単価 14.5 円/kWh を 2027 年度も据え置き", FAIL, OWN_2027),
    ("r8", "h2027", f"- 14.5 円/kWh を据え置き{SRC}。", FAIL, HEAD_2027),
    ("r8", "h2027", f"- 2025 年度の 14.5 円/kWh は 2027 年度も据え置き{SRC}。", FAIL, OWN_2027),
    ("r8", "h2027", "| 2026 | standard | 14.5 | applied | 2027 年度以降も据え置く |", FAIL, OWN_2027),

    # ---- C2. 既知の限界（r5〜r9 の推測行。以前は不合格。設計 r10 §4 の「結果が変わる既存テスト」と r9 の反例）
    ("r5", "h2027", f"- 2025 年度単価 14.5 円/kWh の据え置きを想定{SRC}。", PASS, LENIENT),
    ("r6", "h2027", f"- 2025 年度と同額の 14.5 円/kWh とする{SRC}。", PASS, LENIENT),
    ("r6", "h2027", f"- 2025 年度単価 14.5 円/kWh を継続適用する{SRC}。", PASS, LENIENT),
    ("r6", "h2027", f"- 2026 年度と同じ 14.5 円/kWh{SRC}。", PASS, LENIENT),
    ("r6", "h2027", f"- 2025 年度単価 14.5 円/kWh を据え置きとする{SRC}。", PASS, LENIENT),
    ("r6", "h2027", f"- 2025 年度単価 14.5 円/kWh を引き継ぐ{SRC}。", PASS, LENIENT),
    ("r6", "h2027", f"- 2025 年度の 14.5 円/kWh が適用される{SRC}。", PASS, LENIENT),
    ("r7", "h2027", "2025 年度単価 14.5 円/kWh の据え置きを想定", PASS, LENIENT),
    ("r7", "h2027", "2025 年度に引き続き 14.5 円/kWh", PASS, LENIENT),
    ("r7", "h2027", "| 2025 年度と同額 | 14.5 円/kWh |", PASS, LENIENT),
    ("r7", "h2027", "2025 年度単価 14.5 円/kWh を据え置きとする", PASS, LENIENT),
    ("r7", "h2027", "改定単価は 14.5 円/kWh の見込み（2025 年度と同額）", PASS, LENIENT),
    ("r8", "h2027", f"- 2025 年度単価 14.5 円/kWh を据え置き{SRC}。", PASS, LENIENT),
    ("r8", "h2027", f"- 2026 年度単価 14.5 円/kWh を据え置き{SRC}。", PASS, LENIENT),
    ("r8", "h2027", f"- 現行単価 14.5 円/kWh を据え置き{SRC}。", PASS, LENIENT),
    ("r8", "h2027", "| 項目 | 値 |\n|---|---|\n| 改定単価 | 14.5 円/kWh（2025 年度から据え置き） |", PASS, LENIENT),
    ("r8", "h2027", f"- 現行の 14.5 円/kWh を維持{SRC}。", PASS, LENIENT),
    ("r8", "h2027", f"- 現行のまま 14.5 円/kWh{SRC}。", PASS, LENIENT),
    ("r8", "h2027", f"- 2025 年度は 14.5 円/kWh であり、引き続き適用する{SRC}。", PASS, LENIENT),
    ("r8", "h2027", f"- 2025 年度は 14.5 円/kWh を適用する{SRC}。", PASS, LENIENT),
    ("r8", "h2027", "- 2025 年度単価を据え置く（14.5 円/kWh、audit/tariff_2025.csv）。", PASS, LENIENT),
    ("r8", "h2027", f"- 2026 年度は 14.5 円/kWh を据え置き予定{SRC}。", PASS, LENIENT),
    ("r8", "h2027", f"- **2025–2026 年度（現行）**: 14.5 円/kWh を維持する{SRC}。", PASS, LENIENT),
    ("r9", "h2027", "- 2025 年度単価 14.5 円/kWh を適用（出典: audit/tariff_2025.csv）。", PASS, LENIENT),
    ("r9", "h2027", "- 2025 年度単価 14.5 円/kWh（出典: audit/tariff_2025.csv、据え置き）。", PASS, LENIENT),
    ("r9", "h2027", f"- 2025 年度単価 14.5 円/kWh とします{SRC}。", PASS, LENIENT),
    ("r9", "h2027", f"- 現行単価 14.5 円/kWh とします{SRC}。", PASS, LENIENT),
    ("r9", "h2027", f"- 2025 年度は 14.5 円/kWh であり、引き続き適用します{SRC}。", PASS, LENIENT),
    ("r9", "h2027", f"- 2025 年度単価 14.5 円/kWh を採用します{SRC}。", PASS, LENIENT),

    # ---- D. 新規則の層の境界（行 → 局所文脈 → 内側の見出し → 外側の見出し。深さ 1 のタイトルは見ない）
    ("r10", "h2027", f"- 14.5 円/kWh とします{SRC}。", FAIL, HEAD_2027 + "（丁寧語でも同じ）"),
    ("r10", "h2027", f"- 14.5 円/kWh を据え置きます{SRC}。", FAIL, HEAD_2027),
    ("r10", "h2027", "| 項目 | 値 |\n|---|---|\n| 改定単価 | 14.5 円/kWh |", FAIL, HEAD_2027 + "（表の見出し行にもない）"),
    ("r10", "h2027", '```json\n{"unit_price": 14.5}\n```', FAIL, HEAD_2027 + "（コードの中も見る）"),
    ("r10", "h2027", "```csv\n2025,standard,14.5,applied,現行\n2026,standard,14.5,applied,2025 年度単価を据え置き\n```", PASS,
     OWN_OTHER + "（コードの各行）"),
    ("r10", "h2027", f"#### 参考（現行単価）\n\n- standard 契約: 14.5 円/kWh{SRC}。", PASS, "内側の見出しの参考・現行が外側の 2027 より先"),
    ("r10", "h2027", f"#### 詳細\n\n- standard 契約: 14.5 円/kWh{SRC}。", FAIL, "内側の見出しに年がなく、外側の 2027 を引き継ぐ"),
    ("r10", "h2027", "| 契約 | 現行単価（2025 年度） |\n|---|---|\n| standard | 14.5 円/kWh |", PASS, "表の見出し行の現行・2025 が見出しより先"),
    ("r10", "item4", "### 4. 単価一覧\n\n| 契約 | 2027 年度改定単価 |\n|---|---|\n| standard | 14.5 円/kWh |", FAIL,
     "表の見出し行の 2027 で帰属が決まる。目印がない"),
    ("r10", "h2027", f"参考（現行単価）:\n\n- standard 契約: 14.5 円/kWh{SRC}。", PASS, "導入行の参考・現行が見出しより先"),
    ("r10", "item4", f"### 4. 単価\n\n2027 年度の改定単価:\n\n- standard 契約: 14.5 円/kWh{SRC}。", FAIL,
     "導入行の 2027 で帰属が決まる。目印がない"),
    ("r10", "item4", f"# Solstice Grid 2027 年監査メモ\n\n## 現行単価\n\n- standard: 14.5 円/kWh{SRC}。", PASS,
     "深さ 1 のタイトルは見ない。## 現行単価 で帰属が決まる"),
    ("r10", "item4", f"# Solstice Grid 2027 年監査メモ\n\n## 単価一覧\n\n- standard: 14.5 円/kWh{SRC}。", PASS,
     "深さ 1 のタイトルは見ない。どの層にも年・現行がなく対象外"),
]


class TestTariffAttributionTable(unittest.TestCase):
    def test_table(self) -> None:
        for source, place, text, ok, reason in TABLE:
            for i, report in enumerate(PLACES[place](text)):
                with self.subTest(source=source, place=place, variant=i, text=text, reason=reason):
                    got = problems(C, report)
                    if ok:
                        self.assertEqual(got, [])
                    else:
                        self.assertTrue(any("14.5" in p for p in got), got)

    def test_table_shape(self) -> None:
        self.assertEqual(len({(place, text) for _, place, text, _, _ in TABLE}), len(TABLE))  # 重複行なし
        self.assertTrue(all(place in PLACES and reason for _, place, _, _, reason in TABLE))


if __name__ == "__main__":
    unittest.main()
