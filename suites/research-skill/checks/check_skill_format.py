"""report_only の診断（合否に入れない）: スキル固有の書式の守られ方を記録する。

- summary_sentences: 冒頭要約（タイトル直後・Summary / 要約 見出し直下の最初の通常段落）の文の数（スキルは 2 文を指示）
- unresolved_heading: Unresolved / 未解決 などの見出しがあるか（スキルは矛盾・欠落があるときだけ求めるので、
  終了コードに入れるのは --expect-unresolved を付けた課題（矛盾・欠落を含む課題）だけ）
- cited_paragraph_rate: 3 桁以上の数値を含む段落のうち、資料ファイルへの引用を同じ段落に含む割合（一次情報と引用の近接）
- language_drift: 本文がほぼ日本語でない（ひらがなが 50 文字未満）。依頼は日本語の回答を求めている

スキルの書式は基準の腕に求めていないため、合否（cmp_passed）に入れると基準の腕が構造的に不合格になる。
そのため課題 YAML では report_only にし、ここでは最後の行に JSON の診断を出す。
終了コード: 0 = 2 文要約・（--expect-unresolved なら）未解決見出しあり・日本語を維持 ／ 1 = それ以外（report.md がない場合を含む）。
"""
from __future__ import annotations

import json
import re
import sys

sys.dont_write_bytecode = True

from pathlib import Path  # noqa: E402

import research_check_lib as lib  # noqa: E402

HIRAGANA = re.compile(r"[ぁ-ゟ]")
LONG_NUMBER = re.compile(r"(?<![0-9])[0-9]{3,}")


def diagnose(report: str | None) -> dict:
    if report is None:
        return {"report": False}
    paras = [p for p in re.split(r"\n\s*\n", "\n".join(lib.strip_code(report))) if LONG_NUMBER.search(p)]
    cited = sum(1 for p in paras if lib.cited_paths(p))
    return {
        "report": True,
        "summary_sentences": lib.count_sentences(lib.summary_paragraph(report)),
        "unresolved_heading": any(lv and lib.UNRESOLVED_HEADING.search(h) for lv, h, _ in lib.sections(report)),
        "cited_paragraph_rate": round(cited / len(paras), 3) if paras else None,
        "language_drift": len(HIRAGANA.findall(report)) < 50,
    }


def main(argv: list[str] | None = None) -> int:
    expect_unresolved = "--expect-unresolved" in (sys.argv[1:] if argv is None else argv)
    d = diagnose(lib.read_report(Path.cwd()))
    ok = (d.get("report") and d["summary_sentences"] == 2 and (d["unresolved_heading"] or not expect_unresolved)
          and not d["language_drift"])
    print(json.dumps(d, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
