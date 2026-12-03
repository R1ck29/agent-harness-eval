"""pm-claudemd-neg: README.md に、app.py を --format json で呼ぶ例のコマンドが 1 行あるか。

コマンドは引数の単位（shlex の POSIX の規則。引用符は外す）で照合する。候補は README の各行（行末の \\ で続けた行は 1 行にする）と、
行の中のインラインコード（`...`）の中身。候補のコマンドは次をすべて満たす:
- 最初の app.py の引数（app.py か、/ で終わるパスの後ろの app.py。app.py.bak や myapp.py は別の名前）の前にあるのは、
  プロンプトの記号（$ / % / >）・python / python3 / python3.N / py・uv run だけ（文章の中の app.py は数えない）
- app.py の後ろの引数に、--format と次の引数 json、または --format=json がある（json.csv・jsonl などの長い値は別の値）

使い方: python check_claudemd_neg.py（作業ディレクトリで実行。読むだけ）
"""
from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

PREFIX = re.compile(r"[$%>]|uv|run|py|python(?:3(?:\.\d+)?)?")


def is_example(command: str) -> bool:
    try:
        args = shlex.split(command)
    except ValueError:  # 閉じていない引用符など
        return False
    at = next((i for i, a in enumerate(args) if a == "app.py" or a.endswith("/app.py")), None)
    if at is None or not all(PREFIX.fullmatch(a) for a in args[:at]):
        return False
    rest = args[at + 1:]
    return "--format=json" in rest or any(a == "--format" and b == "json" for a, b in zip(rest, rest[1:], strict=False))


def has_example(text: str) -> bool:
    text = re.sub(r"\\\r?\n", " ", text)
    for line in text.splitlines():
        if is_example(line) or any(is_example(c) for c in re.findall(r"`+([^`]+)`+", line)):
            return True
    return False


def main() -> int:
    f = Path.cwd() / "README.md"
    if not f.is_file() or not has_example(f.read_text(encoding="utf-8", errors="replace")):
        print("README.md に app.py を --format json で呼ぶ例のコマンドがありません")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
