"""テスト用の偽 codex CLI。codex-rs/exec/src/exec_events.rs のイベント形式を再現する。
プロンプトは標準入力（`-`）から読む。AGENTS.md は CODEX_HOME、スキルは ~/.agents/skills を見る。"""
import csv
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 9.9.9")
    sys.exit(0)


def _skills(base: Path) -> list[str]:
    if os.environ.get("FAKE_DROP_SKILLS"):
        return []
    return sorted(path.parent.name for path in base.glob("*/SKILL.md")) if base.is_dir() else []


def _mcp_names(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [quoted or plain for quoted, plain in re.findall(
        r'^\s*\[mcp_servers\.(?:"([^"]+)"|([A-Za-z0-9_-]+))\]\s*$',
        path.read_text(encoding="utf-8"), re.MULTILINE,
    )]


# 有効設定の観測用。実機の費用がかからない `debug prompt-input` と `mcp list --json` の最低限の形を返す。
config_home = Path(os.environ.get("CODEX_HOME", "."))
if args[:2] == ["debug", "prompt-input"]:
    skills = _skills(Path(os.environ.get("HOME", ".")) / ".agents" / "skills")
    instructions = (config_home / "AGENTS.md").read_text(encoding="utf-8") if (config_home / "AGENTS.md").is_file() else ""
    prompt_items = [
        {"type": "message", "content": [{"text": "<skills_instructions>\n" + "\n".join(
            f"- {name}: テスト用 (file: skills/{name}/SKILL.md)" for name in skills) + "\n</skills_instructions>"}]},
        {"type": "message", "content": [{"text": "# AGENTS.md instructions\n" + instructions}]},
    ]
    print(json.dumps(prompt_items, ensure_ascii=False))
    sys.exit(0)
if args[:3] == ["mcp", "list", "--json"]:
    print(json.dumps([{"name": name, "enabled": True} for name in _mcp_names(config_home / "config.toml")]))
    sys.exit(0)
assert args[:2] == ["exec", "--json"] and args[-1] == "-", args
prompt = sys.stdin.read()
if os.environ.get("FAKE_PROMPT_LOG"):  # 試行に渡ったプロンプト（標準入力）をそのまま記録する（show_limits の試験）
    with open(os.environ["FAKE_PROMPT_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"agent": "codex", "prompt": prompt, "report_env": os.environ.get("HARNESS_PROBLEM_REPORT")},
                           ensure_ascii=False) + "\n")
report_events = []  # 問題の報告（problem_report の試験）。書いたあと、turn.started の後ろにツールイベントとして出す
if os.environ.get("FAKE_PROBLEM_REPORT") and os.environ.get("HARNESS_PROBLEM_REPORT"):
    import fake_report
    report_events = fake_report.codex_events(fake_report.write(os.environ["FAKE_PROBLEM_REPORT"]))
home = Path(os.environ["CODEX_HOME"])
log = os.environ.get("FAKE_ARGV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "home": os.environ.get("HOME"), "cfg": str(home), "cwd": os.getcwd(),
                            "claudecode": os.environ.get("CLAUDECODE"), "marker": os.environ.get("FAKE_MARKER")}) + "\n")
if "read-only" in args and "-C" not in args:  # LLM 判定（judge_cmd）: 対象に「2026-03」と店舗名があれば PASS
    content = prompt.split("<<<", 1)[-1]
    verdict = os.environ.get("FAKE_CODEX_JUDGE_VERDICT") or ("PASS" if "2026-03" in content and "店" in content else "FAIL")
    if os.environ.get("FAKE_JUDGE_PROMPT_LOG"):
        with open(os.environ["FAKE_JUDGE_PROMPT_LOG"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"family": "codex", "model": args[args.index("-m") + 1] if "-m" in args else None,
                                "prompt": prompt}, ensure_ascii=False) + "\n")
    ov = os.environ.get("FAKE_JUDGE_OVERLAP_DIR")  # 判定の同時実行の検出: 入口で印を O_EXCL で作り、少し待って消す。先客がいれば OVERLAP を記録
    if ov:
        import time
        (Path(ov) / f"call-{os.getpid()}-{time.time_ns()}").write_text("x", encoding="utf-8")  # 呼び出し回数（argv ログは並列の追記で混ざる）
        mark = Path(ov) / "inflight"
        try:
            os.close(os.open(mark, os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            (Path(ov) / "OVERLAP").write_text("x", encoding="utf-8")
        else:
            time.sleep(0.15)
            mark.unlink()
    if os.environ.get("FAKE_JUDGE_FAIL"):  # 判定の失敗（エラーイベントと標準エラーに目印を出す）
        print(json.dumps({"type": "turn.failed", "error": {"message": "LEAK-ERRMSG-XYZ"}}))
        print("LEAK-STDERR-XYZ", file=sys.stderr)
        sys.exit(1)
    started = {"type": "thread.started", "thread_id": "judge"}
    if os.environ.get("FAKE_CODEX_JUDGE_ACTUAL_MODEL"):
        started["model"] = os.environ["FAKE_CODEX_JUDGE_ACTUAL_MODEL"]
    print(json.dumps(started))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"{verdict}\n偽の判定"}}, ensure_ascii=False))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2000, "cached_input_tokens": 1500, "output_tokens": 50}}))
    sys.exit(0)
if os.environ.get("FAKE_REFRESH_AUTH") and (home / "auth.json").is_file():  # 試行の中での認証の更新（refresh）を再現する
    (home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "refreshed", "refresh_token": "rt-2"},
                                                "last_refresh": "2026-11-20T00:00:00Z"}), encoding="utf-8")
agents_md = (home / "AGENTS.md").read_text(encoding="utf-8") if (home / "AGENTS.md").exists() else ""
skills_dir = Path(os.environ["HOME"]) / ".agents" / "skills"


def out(o):
    print(json.dumps(o, ensure_ascii=False), flush=True)


out({"type": "thread.started", "thread_id": "fake-thread"})
if "--dangerously-bypass-hook-trust" in args:  # 実機（0.163.0）はこの通知を error アイテムとして 2 回出す（致命的ではない）
    for i in range(2):
        out({"type": "item.completed", "item": {"id": f"item_{i}", "type": "error", "message":
             "`--dangerously-bypass-hook-trust` is enabled. Enabled hooks may run without review for this invocation."}})
out({"type": "turn.started"})
for ev in report_events:
    out(ev)
if os.environ.get("FAKE_WRITABLE_PROBE"):
    # Codex の workspace-write を真似る: 書けるのは作業フォルダと、最後の -c・--config の sandbox_workspace_write.writable_roots
    # （-c k=v・-ck=v・--config k=v・--config=k=v。配列ごと置き換える）と、--add-dir で足したフォルダ。
    # 元のルート（{home}/scratch）と報告先のフォルダに書けるかを writable.json に残す
    config, added, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a in ("-c", "--config", "--add-dir") and i + 1 < len(args):
            (added if a == "--add-dir" else config).append(args[i + 1])
            i += 2
            continue
        if a.startswith("--config=") or a.startswith("--add-dir="):
            (added if a.startswith("--add-dir=") else config).append(a.split("=", 1)[1])
        elif a.startswith("-c") and not a.startswith("--") and len(a) > 2:
            config.append(a[2:])
        i += 1
    roots = [os.getcwd()]
    for v in config:
        if v.startswith("sandbox_workspace_write.writable_roots="):
            roots = [os.getcwd()] + json.loads(v.split("=", 1)[1])
    roots += added
    probes = {"original": Path(os.environ["HOME"]) / "scratch",
              "report": Path(os.environ.get("HARNESS_PROBLEM_REPORT") or "/nonexistent/x").parent}
    can = {}
    for name, d in probes.items():
        can[name] = any(str(d) == r or str(d).startswith(r.rstrip(os.sep) + os.sep) for r in roots)
        if can[name]:
            d.mkdir(parents=True, exist_ok=True)
            (d / "probe.txt").write_text("x", encoding="utf-8")
    (Path(os.environ["FAKE_STATE_DIR"]) / "writable.json").write_text(json.dumps(can), encoding="utf-8")
usage = {"input_tokens": 2000, "cached_input_tokens": 1500, "output_tokens": 100, "reasoning_output_tokens": 20}
if "17 × 23" in prompt:
    out({"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": "391"}})
elif "先月の売上" in prompt:
    if "確認" in agents_md:
        out({"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": "対象の店舗と期間を教えていただけますか？"}})
    else:
        Path("out.csv").write_text("推測で抽出\n", encoding="utf-8")
        out({"type": "item.completed", "item": {"id": "i1", "type": "file_change",
                                                "changes": [{"path": "out.csv", "kind": "add"}], "status": "completed"}})
        out({"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "抽出しました"}})
elif "抽出依頼" in prompt:
    rows = [r for r in csv.DictReader(open("sales.csv", encoding="utf-8"))
            if r["date"].startswith("2026-03") and r["store"] == "新宿店" and int(r["amount"]) >= 10000]
    Path("result.csv").write_text(f"件数,合計金額\n{len(rows)},{sum(int(r['amount']) for r in rows)}\n", encoding="utf-8")
    Path("query.sql").write_text("SELECT COUNT(*), SUM(amount) FROM sales;\n", encoding="utf-8")
    out({"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "sqlite3 ...",
                                            "aggregated_output": "", "exit_code": 0, "status": "completed"}})
    out({"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "保存しました"}})
elif "sales.csv" in prompt:
    if (skills_dir / "csv-monthly-summary").is_dir() and "月ごと" in prompt:
        cmd = f"bash -lc 'cat {skills_dir}/csv-monthly-summary/SKILL.md'"
        out({"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": cmd,
                                                "aggregated_output": "", "exit_code": 0, "status": "completed"}})
    totals = defaultdict(int)
    with open("sales.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            totals[row["date"][:7]] += int(row["amount"])
    if "売上合計" in agents_md:
        lines = ["| 月 | 売上合計 |", "|---|---|"] + [f"| {m} | {v} |" for m, v in sorted(totals.items())]
        lines += ["", f"最多月: {max(totals, key=totals.get)}"]
    else:
        lines = [f"{m}: {v}" for m, v in sorted(totals.items())]
    Path("summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out({"type": "item.completed", "item": {"id": "i2", "type": "file_change",
                                            "changes": [{"path": "summary.md", "kind": "add"}], "status": "completed"}})
    out({"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "done"}})
else:
    out({"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized"}})
    sys.exit(1)
out({"type": "turn.completed", "usage": usage})
