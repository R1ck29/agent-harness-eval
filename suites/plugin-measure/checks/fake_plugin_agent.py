"""合成ラン用の偽 claude CLI（モデル・ネットワーク・認証情報は使わない。標準ライブラリだけ）。

Claude Code の `-p --output-format stream-json --verbose` の形（2.1.333 で見えるもの）を再現する:
init の plugins / skills / slash_commands / agents、Skill・Agent・Write のツール呼び出しと結果（文字数・切り詰め）、
`--include-hook-events` のときの hook_response、result の usage.output_tokens_details.thinking_tokens・
total_cost_usd・modelUsage（複数モデル）。

課題 ID・プロファイル ID・試行番号は、runner が作る作業ディレクトリの道筋（.../trials/<課題>/<プロファイル>/<試行>/workdir）から読む。
読み込まれたことにするプラグインは環境変数 PM_FAKE_PLUGIN（slug。空ならプラグインなし）で決める。
課題は常に解く（正解例 references/<課題>/ を作業ディレクトリへ重ね、最終応答の例を返す）。
発火のしかたは BEHAVIOR で決める（どのプロファイルも合否は同じなので、差は発火と消費にだけ出る）。
環境変数 PM_FAKE_REFERENCES に、正解例の置き場所（suites/plugin-measure/references）を渡す。
"""
import json
import os
import shutil
import sys
from pathlib import Path

MODEL = "claude-sonnet-5-5"
BASE_CONTEXT = 12000
BASE_COST = 0.05
BUILTIN_SKILLS = ["code-review", "debug", "loop"]
# 課題 ID の接頭辞 -> プラグインの slug
TASK_PLUGIN = {"pm-feature-dev": "feature-dev", "pm-code-review": "code-review", "pm-mwg": "modern-web-guidance",
               "pm-typesafe": "typesafe", "pm-autoresearch": "autoresearch", "pm-claudemd": "claude-md-management",
               "pm-eli5": "eli5"}
# 読み込まれたプラグインが init に出す部品（設計 §2.1 の構成を縮めたもの）
INVENTORY = {
    "feature-dev": {"skills": ["feature-dev:feature-dev"], "slash_commands": ["feature-dev:feature-dev"],
                    "agents": ["feature-dev:code-architect", "feature-dev:code-explorer", "feature-dev:code-reviewer"]},
    "code-review": {"skills": ["code-review:code-review"], "slash_commands": ["code-review:code-review"]},
    "modern-web-guidance": {"skills": ["modern-web-guidance:modern-web-guidance", "modern-web-guidance:chrome-extensions"]},
    "typesafe": {"skills": ["typesafe:typesafe-ai"]},
    "autoresearch": {"skills": ["autoresearch:autoresearch"],
                     "slash_commands": ["autoresearch:autoresearch", "autoresearch:plan", "autoresearch:debug"]},
    "claude-md-management": {"skills": ["claude-md-management:claude-md-improver", "claude-md-management:revise-claude-md"],
                             "slash_commands": ["claude-md-management:revise-claude-md"]},
    "eli5": {"skills": ["eli5:eli5"]},
}
# slug -> 振る舞い。skill: 正の課題で呼ぶスキル（素の名前なら組み込みの影）／pos・neg: 呼ぶ試行番号／
# ctx: 開始時の文脈の増分／cost: 費用の倍率／hooks: 常時動く hooks／multi_model: サブエージェントの別モデル
BEHAVIOR = {
    "eli5": {"skill": "eli5:eli5", "pos": {0, 1}, "neg": set(), "ctx": 80, "cost": 1.1, "payload": 1200},
    "code-review": {"skill": "code-review", "pos": {0, 1}, "neg": set(), "ctx": 420, "cost": 1.3, "payload": 4000,
                    "multi_model": True},
    "autoresearch": {"skill": "autoresearch:autoresearch", "pos": {0, 1}, "neg": {0}, "ctx": 900, "cost": 1.2,
                     "payload": 2500, "hooks": True, "truncate": True},
}
DEFAULT_BEHAVIOR = {"pos": {0, 1}, "neg": set(), "ctx": 100, "cost": 1.1, "payload": 1000}


class Stream:
    def __init__(self) -> None:
        self.n = 0

    def out(self, event: dict) -> None:
        print(json.dumps(event, ensure_ascii=False), flush=True)

    def tool(self, name: str, inp: dict, result: str, usage: dict | None = None) -> None:
        self.n += 1
        tid = f"toolu_fake_{self.n}"
        msg = {"model": MODEL, "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}
        if usage:
            msg["usage"] = usage
        self.out({"type": "assistant", "message": msg, "parent_tool_use_id": None})
        self.out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": result}]},
                  "parent_tool_use_id": None})


def overlay(src: Path, dst: Path) -> list[str]:
    """src の中身を dst へ重ね、書いたファイルの相対パスを返す。"""
    changed = []
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst / rel)
        changed.append(rel.as_posix())
    return changed


def model_usage(cost: float, out_tokens: int, thinking: int, multi: bool) -> dict:
    def row(share: float, out: int, think: int) -> dict:
        return {"inputTokens": 40, "outputTokens": out, "cacheReadInputTokens": 20000, "cacheCreationInputTokens": 2000,
                "thinkingTokens": think, "costUSD": round(cost * share, 6), "webSearchRequests": 0}
    if not multi:
        return {MODEL: row(1.0, out_tokens, thinking)}
    return {MODEL: row(0.6, out_tokens - 300, thinking - 60), "claude-haiku-5-5": row(0.1, 100, 20),
            "claude-opus-5-5": row(0.3, 200, 40)}


def main() -> int:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("9.9.9 (Fake Plugin Claude Code)")
        return 0
    sys.stdin.read()  # プロンプトは標準入力から来る。内容は使わない
    workdir = Path.cwd()
    trial_dir = workdir.resolve().parent
    trial, task = int(trial_dir.name), trial_dir.parent.parent.name
    refs = Path(os.environ["PM_FAKE_REFERENCES"])
    plugin = os.environ.get("PM_FAKE_PLUGIN", "")
    behavior = {**DEFAULT_BEHAVIOR, **BEHAVIOR.get(plugin, {})} if plugin else {}
    task_plugin = next((s for pre, s in TASK_PLUGIN.items() if task.startswith(pre + "-")), None)
    kind = "pos" if task.endswith("-pos") else "neg"
    inv = INVENTORY.get(plugin, {})
    hooks = bool(behavior.get("hooks")) and "--include-hook-events" in args
    st = Stream()

    st.out({"type": "system", "subtype": "init", "cwd": str(workdir), "session_id": "fake-session", "model": MODEL,
            "tools": ["Skill", "Agent", "Read", "Write", "Edit", "Bash"], "mcp_servers": [], "permissionMode": "default",
            "claude_code_version": "9.9.9", "output_style": "default",
            "skills": BUILTIN_SKILLS + inv.get("skills", []), "slash_commands": BUILTIN_SKILLS + inv.get("slash_commands", []),
            "agents": ["general-purpose"] + inv.get("agents", []),
            "plugins": [{"name": plugin, "path": "{config_dir}/plugin", "source": f"{plugin}@inline"}] if plugin else []})
    if hooks:
        for name in ("SessionStart:startup", "UserPromptSubmit"):
            st.out({"type": "system", "subtype": "hook_response", "hook_name": name, "exit_code": 0, "outcome": "success"})

    ctx = BASE_CONTEXT + int(behavior.get("ctx", 0))
    first_usage = {"input_tokens": 5, "cache_read_input_tokens": ctx - 5, "cache_creation_input_tokens": 0}
    fired = bool(plugin) and task_plugin == plugin and trial in behavior.get(kind, set())
    if fired:
        skill = behavior.get("skill") or INVENTORY[plugin]["skills"][0]
        body = f"Launching skill: {skill}\n" + "x" * int(behavior.get("payload", 1000))
        st.tool("Skill", {"skill": skill}, body, first_usage)
        first_usage = None
        if hooks:
            st.out({"type": "system", "subtype": "hook_response", "hook_name": "PreToolUse:Bash", "exit_code": 0,
                    "outcome": "success"})
        if behavior.get("truncate"):
            st.tool("Bash", {"command": "python3 bench.py"},
                    "<persisted-output>\nOutput too large (40.0KB). Full output saved to: tool-results/bench.txt\n</persisted-output>")
    changed = overlay(refs / task, workdir) if (refs / task).is_dir() else []
    for rel in changed:
        st.tool("Write", {"file_path": rel, "content": "(synthetic)"}, f"File created successfully at: {rel}", first_usage)
        first_usage = None
    final_file = refs / f"{task}.final_answer.txt"
    message = final_file.read_text(encoding="utf-8").strip() if final_file.is_file() else "完了しました。"
    st.out({"type": "assistant", "message": {"model": MODEL, "content": [{"type": "text", "text": message}],
                                             **({"usage": first_usage} if first_usage else {})},
            "parent_tool_use_id": None})

    cost = round(BASE_COST * float(behavior.get("cost", 1.0)) + (0.02 if fired else 0.0), 6)
    out_tokens, thinking = 600 + (400 if fired else 0), 150 + (100 if fired else 0)
    usage = {"input_tokens": 40, "cache_read_input_tokens": ctx * 2, "cache_creation_input_tokens": 2000,
             "output_tokens": out_tokens, "output_tokens_details": {"thinking_tokens": thinking}}
    mu = model_usage(cost, out_tokens, thinking, bool(behavior.get("multi_model")) and fired)
    st.out({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1200, "num_turns": 2 + len(changed),
            "result": message, "total_cost_usd": round(sum(r["costUSD"] for r in mu.values()), 6), "usage": usage,
            "modelUsage": mu, "terminal_reason": "completed"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
