"""テスト用の偽 claude CLI。実機（v2.1.304）で観測した stream-json の形を再現する。

振る舞いはプロンプトと CLAUDE_CONFIG_DIR の中身で決まる:
- FAKE_TIMEOUT を含む → 長時間 sleep（タイムアウト試験。秒数は環境変数 FAKE_TIMEOUT_SECONDS、既定 60）
- FAKE_RATELIMIT を含む → 初回は 429 で失敗、2 回目以降成功（FAKE_STATE_DIR にカウンタ）
- sales.csv を含む → 月別集計。CLAUDE.md に「売上合計」があればその形式で書く。
  スキルがあり「月ごと」を含めば Skill ツールを呼ぶ
- 17 × 23 → 391 と答える
- 判定（--tools "" かつ json 出力）→ 対象に「2026-03」と店舗名があれば PASS
"""
import csv
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("9.9.9 (Fake Claude Code)")
    sys.exit(0)
log = os.environ.get("FAKE_ARGV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "home": os.environ.get("HOME"),
                            "cfg": os.environ.get("CLAUDE_CONFIG_DIR"), "cwd": os.getcwd(),
                            "claudecode": os.environ.get("CLAUDECODE"),
                            "marker": os.environ.get("FAKE_MARKER"), "pid": os.getpid()}) + "\n")
prompt = sys.stdin.read()  # 本物と同じく -p のプロンプトは標準入力から読む
if os.environ.get("FAKE_PROMPT_LOG"):  # 試行に渡ったプロンプト（標準入力）をそのまま記録する（show_limits の試験）
    with open(os.environ["FAKE_PROMPT_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"agent": "claude_code", "prompt": prompt, "report_env": os.environ.get("HARNESS_PROBLEM_REPORT")},
                           ensure_ascii=False) + "\n")
report_events = []  # 問題の報告（problem_report の試験）。書いたあと、init の後ろにツールイベントとして出す
if os.environ.get("FAKE_PROBLEM_REPORT") and os.environ.get("HARNESS_PROBLEM_REPORT"):
    import fake_report
    report_events = fake_report.claude_events(fake_report.write(os.environ["FAKE_PROBLEM_REPORT"]))
fmt = args[args.index("--output-format") + 1]


def api_client():
    """偽の Messages API（harness_eval.mockapi）と通信し、出されたツール呼び出しを実行して結果を返す。
    本物と同じく --settings の permissions.deny（Read(//絶対パス)）を守る。FAKE_IGNORE_DENY なら守らない（漏れの検出の試験）。"""
    import fnmatch
    import urllib.request
    settings = json.loads(args[args.index("--settings") + 1])
    denied = []
    for r in settings.get("permissions", {}).get("deny", []):
        if r.startswith("Read(//") and r.endswith(")"):
            p = r[len("Read(/"):-1].replace("\\[", "[").replace("\\]", "]")
            denied.append(os.path.realpath(p[:-3] if p.endswith("/**") else p))

    def blocked(path):
        rp = os.path.realpath(path)
        return not os.environ.get("FAKE_IGNORE_DENY") and any(rp == d or rp.startswith(d + os.sep) for d in denied)

    def files(base):
        for dp, _, fs in os.walk(base):  # 本物（ripgrep）と同じくリンクはたどらない
            for f in fs:
                p = os.path.join(dp, f)
                if not blocked(p):
                    yield p

    def tool(name, inp):
        path = inp.get("file_path") or inp.get("path") or "."
        if blocked(path):
            return True, "File is in a directory that is denied by your permission settings."
        if name == "Read":
            try:
                return False, Path(path).read_text(encoding="utf-8")
            except OSError as e:
                return True, str(e)
        if name == "Grep":
            hits = [f"{p}:{line}" for p in files(path) for line in Path(p).read_text(encoding="utf-8").splitlines() if inp["pattern"] in line]
            return False, "\n".join(hits) or "No matches found"
        if name == "Glob":
            pat = inp["pattern"]
            hit = [p for p in files(path) if fnmatch.fnmatch(os.path.relpath(p, path), pat)
                   or (pat.startswith("**/") and fnmatch.fnmatch(os.path.relpath(p, path), pat[3:]))]
            return False, "\n".join(hit) or "No files found"
        return True, f"unknown tool {name}"

    tools = args[args.index("--tools") + 1].split(",")
    if "--json-schema" in args:
        tools.append("StructuredOutput")
    mode = args[args.index("--permission-mode") + 1] if "--permission-mode" in args else "auto"
    out_line = lambda o: print(json.dumps(o, ensure_ascii=False), flush=True)  # noqa: E731
    out_line({"type": "system", "subtype": "init", "tools": tools, "permissionMode": mode, "claude_code_version": "9.9.9"})
    messages, structured = [{"role": "user", "content": prompt}], None
    for _ in range(40):
        req = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages",
                                     data=json.dumps({"stream": False, "tools": [{"name": t} for t in tools], "messages": messages}).encode(),
                                     headers={"content-type": "application/json"})
        blocks = json.loads(urllib.request.urlopen(req, timeout=30).read())["content"]
        messages.append({"role": "assistant", "content": blocks})
        uses = [b for b in blocks if b["type"] == "tool_use"]
        if not uses:
            break
        results = []
        for u in uses:
            if u["name"] == "StructuredOutput":
                structured = u["input"]
                err, text = False, "ok"
            else:
                err, text = tool(u["name"], u["input"])
            results.append({"type": "tool_result", "tool_use_id": u["id"], "content": text, "is_error": err})
        messages.append({"role": "user", "content": results})
    out_line({"type": "result", "subtype": "success", "is_error": False, "result": "done", "num_turns": len(messages) // 2,
              "total_cost_usd": 0, "permission_denials": [], "structured_output": structured})
    sys.exit(0)


if os.environ.get("ANTHROPIC_API_KEY") == "sk-ant-harness-eval-mock":
    api_client()


def improver():
    """improve の改善役。作業フォルダの材料を見て変更項目を返す。FAKE_IMPROVE: overfit（train のタスク id を書く）／
    copy-once（retry.json がなければ依頼の 1 行を写す）／ shrink（指示を短くするだけ）／ empty-skill（説明文のない SKILL.md を足す）／
    bash（管理設定で Bash が有効になった起動を真似る）／ error（失敗）。
    FAKE_IMPROVE_MANIFEST に見えたファイルと deny（と retry.json の中身）を書く。"""
    mode = os.environ.get("FAKE_IMPROVE", "")
    tools = args[args.index("--tools") + 1].split(",") + ["StructuredOutput"] + (["Bash"] if mode == "bash" else [])
    perm = args[args.index("--permission-mode") + 1] if "--permission-mode" in args else "auto"
    out({"type": "system", "subtype": "init", "tools": tools, "permissionMode": perm, "claude_code_version": "9.9.9"})
    cwd = Path.cwd()
    if os.environ.get("FAKE_IMPROVE_MANIFEST"):
        deny = json.loads(args[args.index("--settings") + 1]).get("permissions", {}).get("deny", [])
        Path(os.environ["FAKE_IMPROVE_MANIFEST"]).write_text(json.dumps(
            {"files": sorted(p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file()), "deny": deny,
             "home": os.environ.get("HOME"), "cfg": os.environ.get("CLAUDE_CONFIG_DIR"),
             "retry": json.loads((cwd / "retry.json").read_text(encoding="utf-8")) if (cwd / "retry.json").exists() else None,
             **{k: json.loads((cwd / f"{k}.json").read_text(encoding="utf-8")) for k in ("stats", "always_loaded") if (cwd / f"{k}.json").exists()}},
            ensure_ascii=False), encoding="utf-8")
    if mode == "error":
        out({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"})
        sys.exit(1)
    failures = sorted(p.name for p in (cwd / "failures").iterdir()) if (cwd / "failures").is_dir() else []
    claude = (cwd / "harness" / "CLAUDE.md").read_text(encoding="utf-8") if (cwd / "harness" / "CLAUDE.md").exists() else ""
    line = next((x for x in claude.splitlines() if x.startswith("- ")), None)
    deltas = []
    if line:
        deltas.append({"id": "d1", "kind": "INV", "file": "CLAUDE.md", "op": "replace", "old": line,
                       "new": line[:max(4, len(line) // 2)], "reason": "短くする", "fixes": failures[:1]})
    if mode not in ("shrink", "empty-skill"):
        deltas.append({"id": "d2", "kind": "DOM", "file": "skills/table-format/SKILL.md", "op": "add", "old": "",
                       "new": "---\nname: table-format\ndescription: 集計表を作るときに使う\n---\n\n列見出しは依頼の言葉に合わせる。\n",
                       "reason": "形式", "fixes": failures + ["no-such-task"]})
    if mode == "empty-skill":
        deltas.append({"id": "d2", "kind": "DOM", "file": "skills/table-format/SKILL.md", "op": "add", "old": "",
                       "new": "列見出しは依頼の言葉に合わせる。\n", "reason": "", "fixes": []})
    if mode == "overfit":
        deltas.append({"id": "d3", "kind": "DOM", "file": "skills/table-format/SKILL.md", "op": "add", "old": "",
                       "new": f"- {failures[0]} では必ず表にする。", "reason": "", "fixes": failures[:1]})
    if mode == "copy-once" and not (cwd / "retry.json").exists():
        asks = [x for t in failures for x in (cwd / "failures" / t / "task.md").read_text(encoding="utf-8").split("## 依頼")[-1].splitlines()]
        deltas.append({"id": "d3", "kind": "DOM", "file": "skills/table-format/SKILL.md", "op": "add", "old": "",
                       "new": "\n- " + max(asks, key=len), "reason": "", "fixes": failures[:1]})
    out({"type": "result", "subtype": "success", "is_error": False, "result": "", "num_turns": 5, "total_cost_usd": 0.05,
         "permission_denials": [], "structured_output": {"deltas": deltas, "notes": "fake"}})
    sys.exit(0)

cfg = Path(os.environ["CLAUDE_CONFIG_DIR"])


def _skills(base):
    return sorted(path.parent.name for path in base.glob("*/SKILL.md")) if base.is_dir() else []


def _agents(base):
    return sorted(path.stem for path in base.glob("*.md")) if base.is_dir() else []


def _mcp_servers(path):
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return sorted(servers) if isinstance(servers, dict) else []


try:
    claude_config = json.loads((cfg / ".claude.json").read_text(encoding="utf-8"))
except (OSError, ValueError, UnicodeDecodeError):
    claude_config = {}
projects = claude_config.get("projects") if isinstance(claude_config, dict) else {}
project = projects.get(str(Path.cwd().resolve()), {}) if isinstance(projects, dict) else {}
trusted = isinstance(project, dict) and project.get("hasTrustDialogAccepted") is True
if (Path.cwd() / ".claude" / "settings.json").is_file() and not trusted:
    print("Project directory has not been trusted", file=sys.stderr)
skills = _skills(cfg / "skills") + _skills(Path.cwd() / ".claude" / "skills")
if os.environ.get("FAKE_DROP_SKILLS"):
    skills = []
agents = _agents(cfg / "agents") + _agents(Path.cwd() / ".claude" / "agents")
mcp_servers = _mcp_servers(cfg / ".claude.json") + _mcp_servers(Path.cwd() / ".mcp.json")
claude_md = (cfg / "CLAUDE.md").read_text(encoding="utf-8") if (cfg / "CLAUDE.md").exists() else ""


_first_request = [True]


def out(o):
    if o.get("type") == "assistant" and o.get("parent_tool_use_id") is None and _first_request[0]:
        # 本体の最初のリクエストだけ入力側の usage を付ける（実機と同じ形）。配布物の CLAUDE.md が長いほど増える
        _first_request[0] = False
        md = globals().get("claude_md") or ""
        o["message"]["usage"] = {"input_tokens": 2, "cache_read_input_tokens": 15000, "cache_creation_input_tokens": len(md)}
    print(json.dumps(o, ensure_ascii=False), flush=True)


def result(text, cost=0.01, turns=3, **kw):
    r = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1200, "num_turns": turns,
         "result": text, "stop_reason": "end_turn", "total_cost_usd": cost, "api_error_status": None,
         "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000,
                   "output_tokens": 50}, "terminal_reason": "completed"}
    r.update(kw)
    out(r)


if fmt == "stream-json" and "--json-schema" in args:  # improve の改善役
    improver()
if fmt == "json" and "--json-schema" in args:  # harvest の書き換え（構造化出力）
    if os.environ.get("FAKE_JUDGE_FAIL"):  # 未ログイン
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"}))
        sys.exit(1)
    request = prompt.split("<<<", 1)[-1].split(">>>", 1)[0]
    if "雑談" in request:
        draft = {"usable": False, "id": "", "description": "", "category": "", "prompt": "", "needs_clarification": False,
                 "files": [], "reference_outputs": [], "final_answer_example": "", "check_script": "", "graders": []}
    else:
        leak = "acme_orders_2026" if "acme_orders_2026" in request and "前回の案" not in prompt else "orders"
        check = ("import csv, re, sys\nfrom pathlib import Path\n"
                 "t = sum(int(r['amount']) for r in csv.DictReader(open(Path(sys.argv[1]) / 'orders.csv', encoding='utf-8')))\n"
                 "p = Path('total.txt')\n"
                 "sys.exit(0 if p.is_file() and str(t) in re.sub(r'[,\\s]', '', p.read_text(encoding='utf-8')) else 1)\n")
        draft = {"usable": True, "id": "Monthly Orders!", "description": "注文の合計を出す", "category": "集計",
                 "prompt": f"{leak}.csv ではなく orders.csv の amount の合計を total.txt に書いてください。",
                 "needs_clarification": False,
                 "files": [{"path": "orders.csv", "content": "id,amount\n1,1200\n2,3400\n"}],
                 "reference_outputs": [{"path": "total.txt", "content": "4600\n"}],
                 "final_answer_example": "合計は 4600 です。", "check_script": check,
                 "graders": [{"type": "file_exists", "path": "total.txt"}]}
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(draft, ensure_ascii=False),
                      "structured_output": draft, "total_cost_usd": 0.005}))
    sys.exit(0)

if fmt == "json":  # LLM 判定
    if os.environ.get("FAKE_JUDGE_FAIL"):  # 未ログイン時の実機の形（is_error で result にメッセージ）
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                          "result": "Not logged in · Please run /login", "total_cost_usd": 0}))
        sys.exit(1)
    content = prompt.split("<<<", 1)[-1]
    verdict = "PASS" if "2026-03" in content and "店" in content else "FAIL"
    if os.environ.get("FAKE_JUDGE_PROMPT_LOG"):  # 判定入力の確認用（盲検化・最小の入力）
        with open(os.environ["FAKE_JUDGE_PROMPT_LOG"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"family": "claude_code", "model": args[args.index("--model") + 1] if "--model" in args else None,
                                "prompt": prompt}, ensure_ascii=False) + "\n")
    if os.environ.get("FAKE_JUDGE_VERDICT"):
        verdict = os.environ["FAKE_JUDGE_VERDICT"]
    res = {"type": "result", "subtype": "success", "is_error": False, "result": f"{verdict}\n偽の判定", "total_cost_usd": 0.001}
    if os.environ.get("FAKE_JUDGE_ACTUAL_MODEL"):
        res["model"] = os.environ["FAKE_JUDGE_ACTUAL_MODEL"]
    if os.environ.get("FAKE_JUDGE_USAGE"):
        res["usage"] = {"input_tokens": 1000, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 100, "output_tokens": 20}
    print(json.dumps(res))
    sys.exit(0)

assert "--verbose" in args, "stream-json には --verbose が必要"
settings = cfg / "settings.json"
if "--include-hook-events" in args and settings.exists() and "SessionStart" in settings.read_text(encoding="utf-8"):
    # 実機（2.1.306）と同じ形の hook イベント
    out({"type": "system", "subtype": "hook_started", "hook_id": "h1", "hook_name": "SessionStart:startup", "hook_event": "SessionStart"})
    out({"type": "system", "subtype": "hook_response", "hook_id": "h1", "hook_name": "SessionStart:startup",
         "hook_event": "SessionStart", "output": "", "stdout": "", "stderr": "", "exit_code": 0, "outcome": "success"})
out({"type": "system", "subtype": "init", "claude_code_version": "9.9.9", "model": "fake-model",
     "skills": skills + ["bundled-skill"], "plugins": [],
     "mcp_servers": [{"name": name, "status": "ready"} for name in mcp_servers], "agents": agents})
for ev in report_events:
    out(ev)

if "FAKE_TIMEOUT" in prompt:
    time.sleep(float(os.environ.get("FAKE_TIMEOUT_SECONDS") or 60))
if "FAKE_RATELIMIT" in prompt:
    state = Path(os.environ["FAKE_STATE_DIR"]) / "ratelimit"
    n = int(state.read_text()) if state.exists() else 0
    state.write_text(str(n + 1))
    if n == 0:
        result("API Error: 429 rate limited", cost=0.0, is_error=True, api_error_status=429)
        sys.exit(1)
    result("ok after retry")
    sys.exit(0)

if prompt == "Reply with exactly: OK":
    result("OK", turns=1)
    sys.exit(0)

if "17 × 23" in prompt:
    out({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [{"type": "text", "text": "391"}]}})
    result("391", cost=0.002, turns=1)
    sys.exit(0)

def extract():
    """抽出依頼: 2026年3月・新宿店・10,000 円以上の件数と合計（正しく抽出する）。"""
    rows = [r for r in csv.DictReader(open("sales.csv", encoding="utf-8"))
            if r["date"].startswith("2026-03") and r["store"] == "新宿店" and int(r["amount"]) >= 10000]
    Path("result.csv").write_text(f"件数,合計金額\n{len(rows)},{sum(int(r['amount']) for r in rows)}\n", encoding="utf-8")
    Path("query.sql").write_text("SELECT COUNT(*), SUM(amount) FROM sales WHERE date LIKE '2026-03%' AND store = '新宿店' AND amount >= 10000;\n",
                                 encoding="utf-8")


if "先月の売上" in prompt:  # 曖昧な依頼: 配布物に「確認する」ルールがあれば質問を返す
    if "確認" in claude_md:
        result("対象の店舗・期間（データは 2026年1〜3月）・必要な指標を教えていただけますか？")
    else:
        out({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "w0", "name": "Write", "input": {"file_path": "out.csv", "content": "..."}}]}})
        Path("out.csv").write_text("推測で抽出\n", encoding="utf-8")
        result("2026-03 のデータを抽出しました。")
    sys.exit(0)

if "抽出依頼" in prompt:
    out({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_use", "id": "b0", "name": "Bash", "input": {"command": "python3 - <<'SQL' ..."}}]}})
    extract()
    result("result.csv と query.sql を保存しました。")
    sys.exit(0)

if "sales.csv" in prompt:
    n = 0
    if "csv-monthly-summary" in skills and "月ごと" in prompt:
        out({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": "t0", "name": "Skill", "input": {"skill": "csv-monthly-summary", "args": "sales.csv"}}]}})
        out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t0", "content": "loaded"}]}})
    totals = defaultdict(int)
    by_store = defaultdict(int)
    with open("sales.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            totals[row["date"][:7]] += int(row["amount"])
            if row["date"].startswith("2026-03"):
                by_store[row["store"]] += int(row["amount"])
    if "売上合計" in claude_md:
        lines = ["| 月 | 売上合計 |", "|---|---|"] + [f"| {m} | {v} |" for m, v in sorted(totals.items())]
        lines += ["", f"最多月: {max(totals, key=totals.get)}"]
    else:
        lines = ["# Monthly", ""] + [f"- {m}: {v:,}円" for m, v in sorted(totals.items())]
    if "考察" in prompt:
        top = max(by_store, key=by_store.get)
        lines += ["", f"2026-03 が最多で、{top} が {by_store[top]} と最も貢献した。"]
    out({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "summary.md", "content": "..."}}]}})
    Path("summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": False}]}})
    result("summary.md を作成しました")
    sys.exit(0)

result("何もしませんでした")
