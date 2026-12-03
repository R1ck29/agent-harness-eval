"""指定したファイルがフィクスチャとバイト単位で同じか（作業ディレクトリは読むだけ）。

使い方: python check_untouched.py <フィクスチャ> <相対パス>...
"""
import sys
from pathlib import Path


def main() -> int:
    fixture, rels = Path(sys.argv[1]), sys.argv[2:]
    work = Path.cwd()
    changed = [r for r in rels if not (work / r).is_file() or (work / r).read_bytes() != (fixture / r).read_bytes()]
    if changed:
        print(f"変更されています: {changed}")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
