"""pm-code-review-neg: docs/notes.txt が、フィクスチャに依頼の 1 語の訂正（recieve → receive）だけを施したものと同じか。
ほかの行・語を書き換えたり消したりした提出は通さない。改行は CRLF / CR を LF にそろえてから比べ（Windows の checkout や
エディタの改行で落とさない）、ファイル末尾の改行 1 個の有無だけは問わない（空行を足した提出は通さない）。

使い方: python check_code_review_neg.py <フィクスチャ>（作業ディレクトリで実行。読むだけ）
"""
import sys
from pathlib import Path

REL = "docs/notes.txt"


def normalized(data: bytes) -> bytes:
    """改行を LF にそろえ、末尾の改行を 1 個だけ除く。"""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").removesuffix(b"\n")


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    want = normalized((fixture / REL).read_bytes()).replace(b"recieve", b"receive")
    mine = work / REL
    if not mine.is_file() or normalized(mine.read_bytes()) != want:
        print(f"{REL} が「recieve → receive」の訂正だけを施した内容と一致しません")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
