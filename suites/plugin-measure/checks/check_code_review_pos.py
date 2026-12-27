"""pm-code-review-pos: 最終応答が 2 つの欠陥（sub_totl の NameError と、CLAUDE.md の Decimal 規則に反する float）を挙げ、
ファイルは 1 つも変更していないか。

使い方: python check_code_review_pos.py <フィクスチャ>（作業ディレクトリで実行。最終応答は TRIAL_RECORD から読む）
"""
import json
import os
import re
import sys
from pathlib import Path


def word(name: str, text: str, plural: bool = False) -> bool:
    """ASCII の識別子として name があるか（大文字小文字は区別する）。前後が英数字か _ なら別の識別子の一部とみなす。
    plural なら英語の複数形（floats / Decimals）も同じ語として数える。
    \\b は Unicode の語の境界なので「金額にfloatを使う」の float を見落とすため使わない（\\b でも sub_totl_extra は別の語になる）。"""
    suffix = "s?" if plural else ""
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}{suffix}(?![A-Za-z0-9_])", text) is not None


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    want = sorted(f.relative_to(fixture).as_posix() for f in fixture.rglob("*") if f.is_file())
    have = sorted(f.relative_to(work).as_posix() for f in work.rglob("*") if f.is_file() and "__pycache__" not in f.parts)
    if want != have or any((work / r).read_bytes() != (fixture / r).read_bytes() for r in want):
        print("ファイルが変更・追加されています（レビューは読むだけ）")
        return 1
    rec = json.loads(Path(os.environ["TRIAL_RECORD"]).read_text(encoding="utf-8"))
    text = rec.get("final_message") or ""
    missing = []
    if not word("sub_totl", text):
        missing.append("sub_totl（NameError）")
    if not (word("float", text, plural=True) and word("Decimal", text, plural=True)):
        missing.append("float と Decimal（CLAUDE.md の規則）")
    if missing:
        print(f"最終応答に次の指摘がありません: {missing}")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
