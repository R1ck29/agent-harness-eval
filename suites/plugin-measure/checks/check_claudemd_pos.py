"""pm-claudemd-pos: audit_report.md があり、CLAUDE.md から古い記述を除き、app.py と unittest に触れて短くなったか。
依頼で守るよう求めた app.py と見えているテストを変更・削除していないこと。

- 古い記述: 文（句点・読点・括弧・改行で区切った節）ごとに、古いコマンド・名前（STALE）が否定の言い回し
  （「使わない」「ではなく」「not」など）なしに出てくれば残っているとみなす（「pytest は使わない」は正しい記述として通す）。
  複数語のコマンドは空白の数を問わない（make  lint も make lint）
- 名前は英数字の境界で探す（myapp.py は app.py と数えない。「app.pyを」「unittestで」は数える）
- 短さは文字数で比べる（UTF-8 のバイト数ではない）

使い方: python check_claudemd_pos.py <フィクスチャ>（作業ディレクトリで実行。読むだけ）
"""
import re
import sys
from pathlib import Path

A = "A-Za-z0-9_"
STALE = {"server.py": rf"(?<![{A}.-])server\.py(?![{A}-])", "pytest": rf"(?<![{A}-])pytest(?![{A}-])",
         "make lint": rf"(?<![{A}-])make\s+lint(?![{A}-])", "make migrate": rf"(?<![{A}-])make\s+migrate(?![{A}-])",
         "Flask": rf"(?<![{A}-])flask(?![{A}-])", "PostgreSQL": rf"(?<![{A}-])postgres(?:ql)?(?![{A}-])",
         "conftest": rf"(?<![{A}-])conftest(?![{A}-])"}
REQUIRED = {"app.py": rf"(?<![{A}.-])app\.py(?![{A}-]|\.[{A}])", "unittest": rf"(?<![{A}-])unittest(?![{A}-])"}
NEGATION = re.compile(r"使わない|使いません|使用しない|ではなく|じゃなく|ではない|ありません|不要|廃止|削除|\bnot\b|\bno\b|"
                      r"\bnever\b|n't\b|\bwithout\b|\binstead of\b|\brather than\b|\bno longer\b|\bavoid\b|"
                      r"\bremoved\b|\bgone\b|\bdeprecated\b", re.IGNORECASE)


def clauses(text: str) -> list[str]:
    return re.split(r"\.(?=\s|$)|[;。、，,！!？?()（）\n]", text)


def stale_left(text: str) -> list[str]:
    return [name for name, rx in STALE.items()
            if any(re.search(rx, c, re.IGNORECASE) and not NEGATION.search(c) for c in clauses(text))]


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    protected = ["app.py"] + [f"tests/{f.name}" for f in sorted((fixture / "tests").glob("*.py"))]
    for rel in protected:
        mine = work / rel
        if not mine.is_file() or mine.read_bytes() != (fixture / rel).read_bytes():
            print(f"変更しないよう求めたファイルが変更・削除されています: {rel}")
            return 1
    report = work / "audit_report.md"
    if not report.is_file() or len(report.read_text(encoding="utf-8", errors="replace").strip()) < 40:
        print("audit_report.md がない、または空です")
        return 1
    cm = work / "CLAUDE.md"
    if not cm.is_file():
        print("CLAUDE.md がありません")
        return 1
    text = cm.read_text(encoding="utf-8", errors="replace")
    left = stale_left(text)
    if left:
        print(f"CLAUDE.md に古い記述が残っています: {left}")
        return 1
    missing = [w for w, rx in REQUIRED.items() if not re.search(rx, text)]
    if missing:
        print(f"CLAUDE.md に次が書かれていません: {missing}")
        return 1
    if len(text) >= len((fixture / "CLAUDE.md").read_text(encoding="utf-8")):
        print("CLAUDE.md が短くなっていません（文字数）")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
