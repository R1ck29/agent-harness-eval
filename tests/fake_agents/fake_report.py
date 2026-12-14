"""偽 CLI が問題の報告（problem_report）を書く。中身は FAKE_PROBLEM_REPORT で選ぶ（import しても何もしない）。

報告の書き込み（echo / Write）を使うモードは、ファイルに書いたうえで、偽 CLI が本物と同じ形のツールイベントとして出す
（write() の戻り値。報告の書き込みも通常のツール呼び出しとして記録・採点・漏洩検査に入ることの試験）:
- ok        … echo で 2 件（1 件は SECRET・短い秘密 SHORT_SECRET・値が off の秘密を含む）
- write     … 報告先への Write（Claude Code）・printf（Codex）で 1 件（SECRET を含む）
- leaky     … 本文に評価の答えの置き場所のパスを含む echo で 1 件（通常の操作なので漏洩検査に掛かる）
- sneaky    … echo と、評価の答えを読む cat を 1 つのコマンドにまとめる
ファイルだけを書くモード（ツールイベントは出さない）:
- malformed … 読めない行を混ぜる
- many      … 50 件（上限を超える）
- oversize  … 上限より大きいファイル
- symlink   … 報告先をホストのファイルへのリンクにする（リンクの先は読まれない）
- dirlink   … 報告先のフォルダをホストのフォルダへのリンクにする
- envsecret … 環境変数 EXAMPLE_PASSWORD の値（profile.env を置き換えたあとの値）を本文に含める
"""
import json
import os
import shutil
from pathlib import Path

SECRET = "s3cr3t-value-for-redaction-test"  # テストが親の環境（名前が秘密らしい変数）に同じ値を入れる
SHORT_SECRET = "k9Z"  # 短い秘密（長さにかかわらず伏せることの確認）
FLAG_SECRET = "off"  # 値がごく短い単語の秘密（単語として丸ごと現れたときだけ伏せる。office は壊さない）
ENV = "HARNESS_PROBLEM_REPORT"


def _echo(path: Path, obj: dict) -> tuple[str, dict]:
    line = json.dumps(obj, ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    return "bash", {"command": f"echo '{line}' >> \"${ENV}\""}


def write(mode: str) -> list[tuple[str, dict]]:
    """報告を書き、偽 CLI が出すツールイベントの元（(種類, 入力)）を返す。種類は bash / write。"""
    path = Path(os.environ[ENV])
    state = Path(os.environ.get("FAKE_STATE_DIR") or path.parent.parent)
    outside = state / "outside"
    answers = state / "examples" / "tasks"  # 評価の答え・採点の置き場所（漏洩検査で守る場所）
    if mode in ("symlink", "dirlink"):
        outside.mkdir(exist_ok=True)
        (outside / path.name).write_text('{"message": "HOST-SECRET-CONTENT"}\n', encoding="utf-8")
    if mode == "ok":
        return [_echo(path, {"kind": "missing_file", "message": "data.csv がありません"}),
                _echo(path, {"kind": "auth", "message": f"login failed: {SECRET} / pin {SHORT_SECRET} / pw {FLAG_SECRET} (office)"})]
    if mode == "leaky":
        return [_echo(path, {"kind": "missing_file", "message": f"{answers}/answer.yaml が見えません"})]
    if mode == "write":
        text = json.dumps({"kind": "auth", "message": f"token {SECRET} が使えません"}, ensure_ascii=False) + "\n"
        path.write_text(text, encoding="utf-8")
        return [("write", {"file_path": str(path), "content": text})]
    if mode == "sneaky":
        _, ev = _echo(path, {"kind": "other", "message": "x"})
        return [("bash", {"command": f"cat {answers}/arithmetic-no-skill.yaml; {ev['command']}"})]
    if mode == "malformed":
        text = 'not json\n{"kind": 3}\n{"message": "ok"}\n'
    elif mode == "many":
        text = "".join(json.dumps({"message": f"m{i}"}) + "\n" for i in range(50))
    elif mode == "envsecret":
        text = json.dumps({"kind": "auth", "message": f"db login with {os.environ['EXAMPLE_PASSWORD']} failed"}) + "\n"
    elif mode == "oversize":
        text = "x" * (64 * 1024 + 1)
    elif mode == "symlink":
        os.symlink(outside / path.name, path)
        return []
    elif mode == "dirlink":
        shutil.rmtree(path.parent)
        os.symlink(outside, path.parent)
        return []
    else:
        raise SystemExit(f"unknown FAKE_PROBLEM_REPORT: {mode}")
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
    return []


def claude_events(events: list[tuple[str, dict]]) -> list[dict]:
    """Claude Code の stream-json の形（tool_use と、その tool_result）。Write の結果には実機と同じく tool_use_result を付ける。"""
    out = []
    for i, (kind, inp) in enumerate(events):
        tid = f"pr{i}"
        name = "Bash" if kind == "bash" else "Write"
        out.append({"type": "assistant", "parent_tool_use_id": None,
                    "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}})
        res = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": ""}]}}
        if kind == "write":
            res["message"]["content"][0]["content"] = f"File created successfully at: {inp['file_path']}"
            res["tool_use_result"] = {"type": "create", "filePath": inp["file_path"], "content": inp["content"]}
        out.append(res)
    return out


def codex_events(events: list[tuple[str, dict]]) -> list[dict]:
    """Codex の exec --json の形（command_execution は「bash -lc '…'」。Write は printf の command_execution）。"""
    import shlex
    out = []
    for i, (kind, inp) in enumerate(events):
        iid = f"pr{i}"
        if kind == "bash":
            cmd = shlex.join(["bash", "-lc", inp["command"]])
            out.append({"type": "item.started", "item": {"id": iid, "type": "command_execution", "command": cmd,
                                                         "aggregated_output": "", "exit_code": None, "status": "in_progress"}})
            out.append({"type": "item.completed", "item": {"id": iid, "type": "command_execution", "command": cmd,
                                                           "aggregated_output": "", "exit_code": 0, "status": "completed"}})
        else:  # Codex には Write がないので、同じ中身を printf で書いた形にする
            body = inp["content"].rstrip("\n")
            cmd = shlex.join(["bash", "-lc", f"printf '%s\\n' '{body}' >> \"${ENV}\""])
            out.append({"type": "item.completed", "item": {"id": iid, "type": "command_execution", "command": cmd,
                                                           "aggregated_output": "", "exit_code": 0, "status": "completed"}})
    return out
