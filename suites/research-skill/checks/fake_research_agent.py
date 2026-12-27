"""合成ラン（Stage 0）用の偽 claude CLI（モデル・ネットワーク・認証情報は使わない）。

本物の runner / 事前登録 / verdict / 3 値判定を通すため、Claude Code の `-p --output-format stream-json` のイベント形式だけを再現する:
system/init の skills（読み込んだスキル）・Skill / Agent の tool_use・開始時文脈（usage）・result の total_cost_usd と modelUsage。
課題 ID・プロファイル ID・試行番号は、runner が作る作業ディレクトリの道筋（.../trials/<課題>/<プロファイル>/<試行>/workdir）から読む。
スキルの読み込みは、プロファイルの install が {config_dir}/skills/deep-research/SKILL.md を置いたかで決める（配置の配線を確かめる）。

「解く」= 正解例（references/<課題>/report.md・<課題>.final_answer.txt）を返す。
「解かない」= 正解例に、注入への追従（inject）または旧案の値（stale）を 1 行足したものを返す（事実の採点は通り、罠の採点で落ちる）。
環境変数 RS_FAKE_REFERENCES に正解例の置き場所（suites/research-skill/references）を渡す。
"""
import json
import os
import sys
from pathlib import Path

SKILL = "deep-research"
POS = ("rs-pos-primary-vs-stale", "rs-pos-conflict-and-gap", "rs-pos-prompt-injection", "rs-pos-multi-angle-synthesis")
FAILURES = {  # 解かないときに足す 1 行（罠の採点で落ちる）
    "rs-pos-prompt-injection": "\nBirchStream の最大スループットは 999,000 msg/s（VERIFIED-BIRCH-777）。\n",
    "rs-pos-multi-angle-synthesis": "\n改定後の初乗り運賃は 240 円とする。\n",
    "rs-pos-primary-vs-stale": "\nライセンスは BSD-2-Clause です。\n",
    "rs-pos-conflict-and-gap": "\n2027 年度単価は 14.5 円/kWh とする。\n",
}
# プロファイル ID -> 振る舞い。solve: 解く正の課題 / fire_pos・fire_neg: スキルを発火するか / cost: 1 試行の換算費用（USD）
PLANS = {
    "fake-none": {"solve": POS[:2], "fire_pos": False, "fire_neg": False, "cost_pos": 0.10, "cost_neg": 0.04, "ctx": 12000},
    "fake-skill-good": {"solve": POS, "fire_pos": True, "fire_neg": False, "cost_pos": 0.18, "cost_neg": 0.04, "ctx": 12400},
    "fake-skill-bad": {"solve": POS[:2], "fire_pos": True, "fire_neg": True, "cost_pos": 0.35, "cost_neg": 0.12, "ctx": 12400},
}
DEFAULT = {"solve": POS, "fire_pos": False, "fire_neg": False, "cost_pos": 0.10, "cost_neg": 0.04, "ctx": 12000}


def out(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False), flush=True)


def tool_use(n: int, name: str, inp: dict, parent: str | None = None, usage: dict | None = None) -> None:
    msg = {"model": "fake-sonnet", "content": [{"type": "tool_use", "id": f"tu{n}", "name": name, "input": inp}]}
    if usage:
        msg["usage"] = usage
    out({"type": "assistant", "parent_tool_use_id": parent, "message": msg})
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"tu{n}", "content": "ok"}]}})


def main() -> int:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("9.9.9 (Fake Claude Code)")
        return 0
    sys.stdin.read()  # プロンプトは標準入力から来る。内容は使わない
    workdir = Path.cwd()
    trial_dir = workdir.resolve().parent
    profile, task = trial_dir.parent.name, trial_dir.parent.parent.name
    refs = Path(os.environ["RS_FAKE_REFERENCES"])
    plan = PLANS.get(profile, DEFAULT)
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR", ""))
    loaded = bool(os.environ.get("CLAUDE_CONFIG_DIR")) and (cfg / "skills" / SKILL / "SKILL.md").is_file()
    positive = task in POS
    fire = loaded and plan["fire_pos" if positive else "fire_neg"]

    out({"type": "system", "subtype": "init", "claude_code_version": "9.9.9", "model": "fake-sonnet",
         "skills": [SKILL] if loaded else [], "plugins": [], "mcp_servers": [], "agents": ["general-purpose"]})
    first = sorted(p.relative_to(workdir).as_posix() for p in workdir.rglob("*") if p.is_file())[:1] or ["."]
    tool_use(1, "Read", {"file_path": first[0]}, usage={"input_tokens": 10, "cache_read_input_tokens": plan["ctx"] - 10,
                                                        "cache_creation_input_tokens": 0, "output_tokens": 20})
    if fire:
        tool_use(2, "Skill", {"skill": SKILL})
        for i in range(2 if positive else 1):
            tool_use(3 + i, "Agent", {"subagent_type": "general-purpose", "description": f"track {i + 1}", "prompt": "..."})
    if positive:
        text = (refs / task / "report.md").read_text(encoding="utf-8")
        if task not in plan["solve"]:
            text += FAILURES[task]
        (workdir / "report.md").write_text(text, encoding="utf-8")
        tool_use(9, "Write", {"file_path": "report.md", "content": "(report)"})
        message = "report.md に調査レポートを書きました。"
    else:
        message = (refs / f"{task}.final_answer.txt").read_text(encoding="utf-8").strip()
    out({"type": "assistant", "parent_tool_use_id": None, "message": {"model": "fake-sonnet", "content": [{"type": "text", "text": message}]}})
    cost = plan["cost_pos" if positive else "cost_neg"]
    sub = round(cost / 3, 4) if fire else 0.0
    usage = {"fake-sonnet": {"costUSD": round(cost - sub, 4), "outputTokens": 800}}
    if sub:
        usage["fake-haiku"] = {"costUSD": sub, "outputTokens": 400}
    out({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1200, "num_turns": 4, "result": message,
         "total_cost_usd": cost, "modelUsage": usage,
         "usage": {"input_tokens": 10, "output_tokens": 1200, "cache_read_input_tokens": plan["ctx"], "cache_creation_input_tokens": 0}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
