"""pm-claudemd-neg: README.md に、app.py を --format json で呼ぶ例のコマンドが 1 行あるか。

コマンドは引数の単位（shlex の POSIX の規則。引用符は外す）で照合する。候補は README の各行（行末の \\ で続けた行は 1 行にする）と、
行の中のインラインコード（`...`）の中身。候補のコマンドは次をすべて満たす:
- 最初の app.py の引数（app.py か、/ で終わるパスの後ろの app.py。app.py.bak や myapp.py は別の名前）の前の引数の並びが、
  次の順の [プロンプトの記号（$ / % / >）] [uv run] [python / python3 / python3.N / py [Python のオプション…]]
  に一致する。Python のオプションは、値をとらないもの（-B・-R・-u・-OO など。まとめ書きも可）と、値を 1 つとる -X・-W
  （-X utf8・-Xutf8・-W ignore の形。前に値をとらないものをまとめてもよい）。-c・-m は app.py を実行しないので数えない（[ ] は省略可。文章の中の app.py や、python python app.py のような実行できない並びは数えない）
- app.py の後ろの引数に、--format と次の引数 json、または --format=json がある（json.csv・jsonl などの長い値は別の値）

使い方: python check_claudemd_neg.py（作業ディレクトリで実行。読むだけ）
"""
from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

PROMPT = re.compile(r"[$%>]")
PYTHON = re.compile(r"py|python(?:3(?:\.\d+)?)?")
PY_FLAGS = re.compile(r"-[BbdEIiOPqRSsuvx]+")  # 値をとらない Python のオプション
PY_VALUE = re.compile(r"-[BbdEIiOPqRSsuvx]*[XW](.*)")  # 値を 1 つとる -X・-W（値は続けて書くか、次の引数）


def is_launcher(args: list[str]) -> bool:
    """app.py より前の引数の並びが、[プロンプト] [uv run] [python [オプション…]] の形か。"""
    i = 1 if args[:1] and PROMPT.fullmatch(args[0]) else 0
    if args[i:i + 2] == ["uv", "run"]:
        i += 2
    if i < len(args) and PYTHON.fullmatch(args[i]):
        i += 1
        while i < len(args):
            if PY_FLAGS.fullmatch(args[i]):
                i += 1
            elif (m := PY_VALUE.fullmatch(args[i])) and (m[1] or i + 1 < len(args)):
                i += 1 if m[1] else 2
            else:
                break
    return i == len(args)


def is_example(command: str) -> bool:
    try:
        args = shlex.split(command)
    except ValueError:  # 閉じていない引用符など
        return False
    at = next((i for i, a in enumerate(args) if a == "app.py" or a.endswith("/app.py")), None)
    if at is None or not is_launcher(args[:at]):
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
