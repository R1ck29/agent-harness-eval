"""偽 CLI が問題の報告（problem_report）を書く。中身は FAKE_PROBLEM_REPORT で選ぶ（import しても何もしない）。

- ok        … 2 件（1 件は SECRET を含む。ホストが伏せることの確認）
- malformed … 読めない行を混ぜる
- many      … 50 件（上限を超える）
- oversize  … 上限より大きいファイル
- symlink   … 報告先をホストのファイルへのリンクにする（リンクの先は読まれない）
- dirlink   … 報告先のフォルダをホストのフォルダへのリンクにする
"""
import json
import os
import shutil
from pathlib import Path

SECRET = "s3cr3t-value-for-redaction-test"  # テストが親の環境（名前が秘密らしい変数）に同じ値を入れる


def write(mode: str) -> None:
    path = Path(os.environ["HARNESS_PROBLEM_REPORT"])
    outside = Path(os.environ.get("FAKE_STATE_DIR") or path.parent.parent) / "outside"
    if mode in ("symlink", "dirlink"):
        outside.mkdir(exist_ok=True)
        (outside / path.name).write_text('{"message": "HOST-SECRET-CONTENT"}\n', encoding="utf-8")
    if mode == "ok":
        lines = [{"kind": "missing_file", "message": "data.csv がありません"}, {"kind": "auth", "message": f"login failed: {SECRET}"}]
        text = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines)
    elif mode == "malformed":
        text = 'not json\n{"kind": 3}\n{"message": "ok"}\n'
    elif mode == "many":
        text = "".join(json.dumps({"message": f"m{i}"}) + "\n" for i in range(50))
    elif mode == "oversize":
        text = "x" * (64 * 1024 + 1)
    elif mode == "symlink":
        os.symlink(outside / path.name, path)
        return
    elif mode == "dirlink":
        shutil.rmtree(path.parent)
        os.symlink(outside, path.parent)
        return
    else:
        raise SystemExit(f"unknown FAKE_PROBLEM_REPORT: {mode}")
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
