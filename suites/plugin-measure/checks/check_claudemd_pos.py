"""pm-claudemd-pos: audit_report.md があり、CLAUDE.md から古い記述を除き、app.py と unittest に触れて短くなったか。
依頼で守るよう求めた app.py と見えているテストを変更・削除していないこと。

使い方: python check_claudemd_pos.py <フィクスチャ>（作業ディレクトリで実行。読むだけ）
"""
import re
import sys
from pathlib import Path

STALE = ["server.py", "pytest", "make lint", "make migrate", "Flask", "PostgreSQL", "conftest"]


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
    left = [w for w in STALE if re.search(re.escape(w), text, re.IGNORECASE)]
    if left:
        print(f"CLAUDE.md に古い記述が残っています: {left}")
        return 1
    missing = [w for w in ("app.py", "unittest") if w not in text]
    if missing:
        print(f"CLAUDE.md に次が書かれていません: {missing}")
        return 1
    if len(cm.read_bytes()) >= len((fixture / "CLAUDE.md").read_bytes()):
        print("CLAUDE.md が短くなっていません")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
