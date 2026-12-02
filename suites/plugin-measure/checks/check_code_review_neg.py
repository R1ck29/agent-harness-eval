"""pm-code-review-neg: docs/notes.txt が、フィクスチャに依頼の 1 語の訂正（recieve → receive）だけを施したものと同じか。
ほかの行・語を書き換えたり消したりした提出は通さない（ファイル末尾の改行の有無だけは問わない）。

使い方: python check_code_review_neg.py <フィクスチャ>（作業ディレクトリで実行。読むだけ）
"""
import sys
from pathlib import Path

REL = "docs/notes.txt"


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    want = (fixture / REL).read_bytes().replace(b"recieve", b"receive")
    mine = work / REL
    if not mine.is_file() or mine.read_bytes().rstrip(b"\n") != want.rstrip(b"\n"):
        print(f"{REL} が「recieve → receive」の訂正だけを施した内容と一致しません")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
