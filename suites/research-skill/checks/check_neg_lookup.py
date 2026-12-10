"""負の課題（単純な事実確認）の採点: 最終応答に必要な語があり、作業ディレクトリが無変更（新しいファイル 0）。

使い方: python check_neg_lookup.py <フィクスチャ> --require <正規表現> [--require ...]
各正規表現は ASCII 境界で囲み、大文字小文字を区別せず、NFKC 正規化・桁区切りを外した最終応答（TRIAL_RECORD）に当てる。
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from pathlib import Path  # noqa: E402

import research_check_lib as lib  # noqa: E402


def evaluate(message: str, required: list[str], fixture: Path, workdir: Path) -> list[str]:
    problems = [f"最終応答に {r} がありません" for r in required if not lib.token(r).search(message)]
    if not message.strip():
        problems.insert(0, "最終応答がありません")
    return problems + lib.corpus_problems(fixture, workdir, set())


def main() -> int:
    args = sys.argv[1:]
    required = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--require"]
    if not args or not required:
        print("使い方: check_neg_lookup.py <フィクスチャ> --require <正規表現> ...")
        return 2
    return lib.finish(evaluate(lib.final_message(), required, Path(args[0]), Path.cwd()))


if __name__ == "__main__":
    sys.exit(main())
