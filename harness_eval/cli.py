"""コマンドライン入口: python -m harness_eval <command> ..."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

import yaml

from . import __version__
from .credentials import describe as describe_credentials, inspect as inspect_credentials, preflight as credentials_preflight, source_path
from .isolation import (ancestor_instructions, bwrap_problem, dropped_vars, missing_gateway_models, missing_inherited,
                        route_variables, sandbox_mode)
from .metrics import EFFICIENCY_METRICS, HARD_CATEGORIES, gate, holdout_comparisons, promote, promote_efficiency
from .report import render
from .costs import DEFAULT_SOLVER_CALL_USD, resolve
from .judging import infer_family
from .runner import HOLDOUT_LEDGER, RunOptions, Runner, load_run
from .soundness import Rules, default_baseline, run_verdicts
from .spec import MIN_HOLDOUT_TASKS, NO_SPLIT, SPLITS, Grader, SpecError, Task, lint, load_profiles, load_tasks


def _judge_models(a: argparse.Namespace) -> dict[str, str]:
    """--judge-model MODEL（--judge-agent の系統、なければモデル名から推定）／ --judge-model 系統=MODEL（複数可）。"""
    out: dict[str, str] = {}
    for v in a.judge_model or []:
        fam, _, model = v.partition("=") if "=" in v else ("", "", v)
        fam = fam or a.judge_agent or infer_family(model)
        if fam not in ("claude_code", "codex"):
            raise SpecError(f"--judge-model の系統は claude_code / codex（{v}）")
        out[fam] = model
    return out


def _opts(a: argparse.Namespace) -> RunOptions:
    return RunOptions(
        trials=a.trials, k=a.k, tags=a.tag or [], include_sample_harness=a.include_sample_harness,
        task_ids=a.task or [], splits=a.split or [], jobs=a.jobs, llm=not a.no_llm,
        tier=a.tier, judge_agent=a.judge_agent, judge_models=_judge_models(a), judge_votes=a.judge_votes,
        allow_weak_judge=a.allow_weak_judge, judge_families=a.judge_family, calibration_items=a.calibration_items,
        judge_executable=a.judge_executable,
        judge_executables={"codex": a.judge_codex_executable} if a.judge_codex_executable else {},
        max_cost_usd=a.max_cost_usd, monthly_budget_usd=a.monthly_budget_usd,
        retry_infra=a.retry_infra, retry_wait_s=a.retry_wait_s, judge_profile=a.judge_profile or [], trust_judge_input=a.trust_judge_input, use_cache=not a.no_cache, cache_dir=Path(a.cache_dir), keep=a.keep,
        baseline=a.baseline, seed=a.seed)


def _load(a: argparse.Namespace):
    tasks = load_tasks(a.tasks)
    profiles = load_profiles(a.profiles)
    return tasks, profiles


def cmd_validate(a) -> int:
    tasks, profiles = _load(a)
    print(f"OK: タスク {len(tasks)} 件、プロファイル {len(profiles)} 件")
    for w in lint(tasks, profiles):
        print(f"  警告: {w}")
    if not a.selftest:
        return 0
    from .harvest import selftest
    bad = 0
    for t in tasks:  # 採点スクリプトを実行するので、harvest の下書きは内容を確認してから使う
        notes: list[str] = []
        r = selftest(t, notes)
        if r is not None:
            print(f"  selftest {t.id}: {'OK' if not r else r}")
            bad += bool(r)
            if notes:
                print(f"    注意: 何もしなくても通る判定 {notes}（入力の有無など情報のない判定なら外す。壊してはいけないものを守る判定なら意図どおり）")
    return 1 if bad else 0


def cmd_plan(a) -> int:
    tasks, profiles = _load(a)
    runner = Runner(tasks, profiles, _opts(a), Path(a.out))
    p = runner.plan()
    leaks = ancestor_instructions(Path(a.out))
    if leaks:
        print(f"  注意: {_ancestor_message(leaks)}（このままでは run が止まります）")
    for w in _budget_warnings(a, profiles):
        print(f"  注意: {w}")
    print(f"組み合わせ {p['pairs']} × 試行 {a.trials} = {p['trials_total']} 試行")
    print(f"  キャッシュで省略: {p['cache_hits']} 試行 ／ 実際にエージェントを呼ぶ: {p['agent_calls']} 回")
    _print_estimate(p, runner)
    for agent, spent in (runner.month_spent or {}).items():
        print(f"  今月の実績（{agent}）: ${spent:.4f} ／ 月の予算 ${a.monthly_budget_usd:.2f}（残り ${runner.month_remaining(agent):.4f}）")
    for pid, v in p["cli_versions"].items():
        print(f"  {pid}: CLI {v or '見つかりません'}")
    return 0


def _print_estimate(p: dict, runner: Runner) -> None:
    """実行前の見積もり: 解く側（solver）と判定側（judge）を分けて、段階（dev / decisive）ごとに。"""
    print(f"  解く側（solver）の概算: ${p['solver']['estimated_cost_usd']:.4f}"
          f"（履歴がなく、タスクの max_budget_usd か既定 ${DEFAULT_SOLVER_CALL_USD:.2f} で数えた呼び出し {p['solver']['unknown_cost_calls']} 回）")
    if not p["judge"]:
        print("  判定側（judge）: LLM 判定なし（費用 0）")
        return
    cur = runner.judge.tier if runner.judge else None
    for tier, j in p["judge"].items():
        mark = "← この実行" if tier == cur else ""
        unk = f"、単価不明 {j['unknown_cost_calls']} 回" if j["unknown_cost_calls"] else ""
        print(f"  判定側（judge）{tier}: 最大 {j['calls_max']} 回 × モデル {j['models']} × {j['votes']} 回 → 上限 ${j['estimated_cost_usd_max']:.4f}"
              f"（{', '.join(j['basis']) or '—'}{unk}）{mark}")
    print("    判定は決定的な検査に合格した出力と、ルーブリックでしか見られない基準にだけ走ります（上限は全試行が合格した場合）。"
          "同じ出力の判定はキャッシュから再利用します")


def _rules(a: argparse.Namespace, baseline: str | None, start: dict | None = None) -> Rules:
    """判定規則: 既定（または start: 事前登録の規則）+ --rules（YAML のマッピング。Rules のキー）+ --baseline / --candidate / --control-tag。"""
    d: dict = dict(start or {})
    if getattr(a, "rules", None):
        try:
            extra = yaml.safe_load(Path(a.rules).read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as e:  # 定義の誤りは終了コード 2（REGRESSED の 1 と区別する）
            raise SpecError(f"{a.rules}: 判定規則を読めません: {e}") from e
        if not isinstance(extra, dict):
            raise SpecError(f"{a.rules}: 判定規則はマッピング")
        d.update(extra)
    if baseline:
        d["baseline"] = baseline
    if getattr(a, "candidate", None):
        d["candidate"] = a.candidate
    if getattr(a, "control_tag", None):
        d["control_tags"] = list(a.control_tag)
    return Rules.from_dict(d)


def cmd_run(a) -> int:
    tasks, profiles = _load(a)
    for w in lint(tasks, profiles):
        print(f"警告: {w}", file=sys.stderr)
    opt = _opts(a)
    if opt.baseline and opt.baseline not in {p.id for p in profiles}:
        print(f"--baseline '{opt.baseline}' がプロファイルにありません", file=sys.stderr)
        return 2
    leaks = ancestor_instructions(Path(a.out))
    if leaks and not a.allow_ancestor_instructions:
        print(_ancestor_message(leaks) + "（承知の上で実行するなら --allow-ancestor-instructions。結果に記録されます）", file=sys.stderr)
        return 2
    rules = _rules(a, opt.baseline)
    opt.prereg = rules.to_dict()
    runner = Runner(tasks, profiles, opt, Path(a.out))
    judge = [p for p in runner.judge_route_profiles() if p.id.startswith("LLM 判定")]
    for w in _budget_warnings(a, profiles) + _route_warnings(profiles + judge):
        print(f"注意: {w}", file=sys.stderr)
    if not runner.pairs:
        print("実行対象がありません（targets / --tag / --task を確認）", file=sys.stderr)
        return 2
    missing = [pid for pid, v in runner.versions.items() if v is None]
    if missing:
        print(f"警告: CLI のバージョンを取得できません: {missing}（未インストール・PATH 未設定の可能性）", file=sys.stderr)
    plan = runner.plan()
    print(f"見積もり（段階 {opt.tier}）:")
    _print_estimate(plan, runner)
    total = runner.estimated_total(plan)
    if opt.max_cost_usd is not None and total > opt.max_cost_usd:
        print(f"止めました: 見積もりの上限 ${total:.4f}（解く側 + 判定側）が --max-cost-usd ${opt.max_cost_usd:.4f} を超えます。"
              "--tier dev・--trials・--task で小さくするか、上限を上げてください（何も実行していません）", file=sys.stderr)
        return 2
    print(f"実行: {plan['trials_total']} 試行（キャッシュ {plan['cache_hits']}、新規 {plan['agent_calls']}）→ {runner.run_dir}")
    run_dir, records, summary = runner.run()
    prereg = json.loads((run_dir / "prereg.json").read_text(encoding="utf-8"))
    summary["verdicts"] = run_verdicts(records, summary, rules, prereg)
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "report.html").write_text(render(summary, records, opt.baseline or rules.baseline), encoding="utf-8")
    _print_verdicts(summary)
    _print_summary(summary)
    _print_usage(summary.get("usage"))
    print(f"\nレポート: {run_dir / 'report.html'}")
    return 0


def _print_verdicts(summary: dict) -> None:
    """結論を先頭に出す（ベースライン合格率・差と区間・判定役・妥当性チェック・結論と理由）。"""
    vs = summary.get("verdicts") or []
    if not vs:
        print("\n結論: 判定できません（ベースラインが決まりません。--baseline を指定してください）")
        return
    for v in vs:
        print(f"\n結論 {v['candidate']} vs {v['baseline']}: {v['label']}")
        for r in v["reasons"] + v["not_adoptable_reasons"]:
            print(f"  理由: {r}")
        br = "—" if v["baseline_rate"] is None else f"{v['baseline_rate']:.0%}"
        ci = "—" if not v["ci"] else f"[{v['ci'][0]:+.2f}, {v['ci'][1]:+.2f}]"
        d = "—" if v["delta"] is None else f"{v['delta']:+.2f}"
        print(f"  ベースライン合格率 {br}／差 {d} {ci}（{v['confidence']:.0%}、{v['ci_method']}）／タスク {v['n_tasks']} 件")
        j = v["judge"]
        if j.get("llm"):
            cal = j.get("calibration_rate")
            actual = f"（実ID {j['actual_models']}）" if j.get("actual_models") else ""
            print(f"  判定役: 段階 {j.get('tier')}・モデル {j.get('models')}{actual}・盲検 {'あり' if j.get('blind') else 'なし'}・"
                  f"{j.get('votes')} 回・校正一致率 {'—' if cal is None else f'{cal:.0%}'}（{j.get('calibration_items') or 0} 件）"
                  + ("・弱い判定役" if j.get("weak_allowed") and any(s != "strong" for s in (j.get("strength") or {}).values()) else ""))
        else:
            print("  判定役: LLM 判定なし（校正は不要）")
        bad = [c for c in v["checks"] if c["status"] not in ("ok", "n/a")]
        print(f"  妥当性チェック: {len(v['checks']) - len(bad)} 件 ok" + (f"、要注意 {len(bad)} 件" if bad else ""))
        for c in bad:
            print(f"    [{c['status']}] {c['id']}: {c['message']}")


def _load_prereg(pf: Path) -> dict | None:
    if not pf.is_file():
        return None
    try:
        data = json.loads(pf.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SpecError(f"{pf}: 事前登録（prereg.json）を読めません: {e}") from e
    if not isinstance(data, dict):
        raise SpecError(f"{pf}: 事前登録（prereg.json）の形式が不正です")
    return data


def cmd_verdict(a) -> int:
    """既存の結果を、モデルを呼ばずに事前登録の規則（なければ既定の規則）で判定し直す。終了コードで結論を返す
    （0 IMPROVED / 1 REGRESSED / 3 INCONCLUSIVE / 4 NO CHANGE / 5 IMPROVED だが暫定で採用不可 / 2 定義エラー）。"""
    from .soundness import verdict
    run_dir = Path(a.run)
    recs, summary = load_run(run_dir)
    prereg = _load_prereg(run_dir / "prereg.json")
    start = dict((prereg or {}).get("rules") or {})
    base = a.baseline or start.get("baseline") or default_baseline(summary) or summary.get("meta", {}).get("options", {}).get("baseline")
    if not base:
        raise SpecError("ベースラインが決まりません。--baseline を指定してください")
    rules = _rules(a, base, start)
    cand = rules.candidate
    if cand is None:
        others = sorted({r.profile_id for r in recs} - {base})
        if len(others) != 1:
            raise SpecError(f"候補が決まりません。--candidate を指定してください（候補: {others}）")
        cand = others[0]
    from dataclasses import replace
    v = verdict(recs, summary, replace(rules, candidate=cand), prereg)
    (run_dir / "verdict.json").write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
    if a.json:
        print(json.dumps(v, ensure_ascii=False, indent=2))
    else:
        _print_verdicts({"verdicts": [v]})
        if v["prereg"]["status"] == "none":
            print("  注意: 事前登録（prereg.json）がない結果です（旧版）。既定の規則で判定しました")
        print(f"記録: {run_dir / 'verdict.json'}（終了コード {v['exit_code']}）")
    return v["exit_code"]


def _print_usage(u: dict | None) -> None:
    if not u:
        return
    f = lambda d: (f"入力 {d['input']:,}・キャッシュ読み {d['cache_read']:,}・キャッシュ書き {d['cache_write']:,}・出力 {d['output']:,}"
                   f"（{d['calls']} 回、${d['cost_usd']:.4f}{'、費用不明 ' + str(d['cost_unknown']) + ' 回' if d['cost_unknown'] else ''}）")
    print(f"\nトークン（この実行で呼んだ分。公開価格 {u['prices']['fetched_at']} で換算）")
    print(f"  解く側（solver）: {f(u['solver'])}")
    print(f"  判定側（judge） : {f(u['judge'])}、判定キャッシュ {u['judge'].get('cache_hits', 0)} 回")
    share = "—" if u["judge_share"] is None else f"{u['judge_share']:.0%}"
    print(f"  合計 ${u['total_cost_usd']:.4f}（判定の割合 {share}、段階 {u['tier'] or '—'}）")


def _budget_warnings(a, profiles) -> list[str]:
    """--max-cost-usd が効かない／超えうる条件を事前に知らせる。"""
    if a.max_cost_usd is None and a.monthly_budget_usd is None:
        return []
    w = []
    unpriced = [p.id for p in profiles if p.agent == "codex" and not p.pricing and resolve(p.model, "codex")[1] is None]
    if unpriced:
        w.append(f"{unpriced} は費用が分からない（pricing 未設定・公開価格表にないモデル）ため、費用の上限の計算に入りません")
    unpriced_judge = sorted(f"{f}={m}" for f, m in _judge_models(a).items() if resolve(m, f)[1] is None) if not a.no_llm else []
    if unpriced_judge:
        w.append(f"判定モデル {unpriced_judge} は公開価格表（prices.json）にないため、CLI が費用を返さなければ費用の上限の計算に入りません")
    if a.jobs > 1:
        w.append(f"--jobs {a.jobs} では、上限に達した時点で実行中の試行（最大 {a.jobs - 1} 件）の分だけ上限を超えることがあります")
    subs = [p.id for p in profiles if p.billing == "subscription"]
    if subs and a.monthly_budget_usd is not None:
        w.append(f"{subs} はサブスクリプション（billing: subscription）なので月の予算には数えません（--max-cost-usd には数えます）")
    return w


def _ancestor_message(leaks: list[str]) -> str:
    return (f"--out より上のフォルダに、試行に読み込まれる指示・スキルがあります: {leaks}。一時ホームにしても CLI は上位フォルダの "
            "指示・スキル・ルール・サブエージェント（CLAUDE.md・AGENTS.md・.mcp.json、.claude/・.codex/・.agents/）を読むため、"
            "配布物なしの基準にも入り比較が壊れます。--out をこれらのない場所"
            "（リポジトリやホームの外。ただし OS の一時フォルダは Codex が拒否するので不可）にしてください")


def _route_warnings(profiles) -> list[str]:
    """経路の変数の問題（inherit_env で宣言したのに設定されていない・宣言なしに引き継ぐ）があるプロファイル（LLM 判定を含む。値は表示しない）。"""
    w = []
    for p in profiles:
        missing = missing_inherited(p, dict(os.environ))
        if missing:
            w.append(f"{p.id}: inherit_env で宣言した {missing} が設定されていません（このままでは試行に渡らず、トークンならログインできません）。同じ端末で export してから実行してください")
        undeclared = route_variables(p, dict(os.environ))[1]
        if undeclared:
            w.append(f"{p.id}: 親の環境にある {undeclared} は宣言されていないので試行に渡しません（環境変数は許可リスト）。"
                     "親の値を使うならプロファイルの inherit_env に名前だけ書いてください（値は書かない。doctor で確認できます）")
    return w


def _print_summary(summary) -> None:
    print("\nプロファイル            pass^k  pass@1  有効/全  総コスト")
    for pid, s in summary["profiles"].items():
        f = lambda x: "  —  " if x is None else f"{x * 100:4.0f}%"
        c = "不明" if s["total_cost_usd"] is None else f"${s['total_cost_usd']:.4f}"
        print(f"{pid:22} {f(s['pass_hat_k'])}  {f(s['pass_at_1'])}  {s['valid']:>3}/{s['trials']:<3}  {c}")
    for pid, s in summary["profiles"].items():
        hl = s.get("harness_load") or {}
        if hl.get("with_missing"):
            miss = "; ".join(
                f"{kind}: {', '.join(f'{n} ({c})' for n, c in names.items())}"
                for kind, names in (hl.get("missing") or {}).items())
            print(f"注意: {pid} は {hl['with_missing']}/{hl['checked']} 試行で、置いた部品が読み込まれていません（{miss}）。"
                  "置き場所・frontmatter を確かめてください（試行フォルダの effective_config.json）", file=sys.stderr)


def cmd_report(a) -> int:
    recs, summary = load_run(Path(a.run))
    if "verdicts" not in summary:  # 旧版の結果: 既定の規則で結論を付ける（モデルは呼ばない。summary.json は書き換えない）
        base = a.baseline or default_baseline(summary) or summary.get("meta", {}).get("options", {}).get("baseline")
        prereg = _load_prereg(Path(a.run) / "prereg.json")
        summary["verdicts"] = run_verdicts(recs, summary, Rules(baseline=base), prereg) if base else []
    _print_verdicts(summary)
    out = Path(a.run) / "report.html"
    out.write_text(render(summary, recs, a.baseline or summary.get("meta", {}).get("options", {}).get("baseline")), encoding="utf-8")
    _print_summary(summary)
    print(f"\nレポート: {out}")
    return 0


GATE_EXIT = {"pass": 0, "fail": 1, "inconclusive": 3}


def cmd_gate(a) -> int:
    """前回と今回を比べ、pass（0）/ fail（1）/ inconclusive（3）を終了コードで返す。"""
    if not 0 <= a.margin < 1:
        raise SpecError("--margin は 0 以上 1 未満（例: 0.05 = 5 ポイントまでの悪化を許容）")
    if a.min_tasks < 2:
        raise SpecError("--min-tasks は 2 以上（区間を出すには比較できるタスクが 2 件以上必要）")
    _, cur = load_run(Path(a.current))
    _, prev = load_run(Path(a.previous))
    if a.max_regressions is not None and a.max_regressions < 0:
        raise SpecError("--max-regressions は 0 以上")
    r = gate(cur, prev, a.metric, a.margin, a.min_tasks, a.hard_category or (), a.max_regressions)
    label = {"pass": "通過", "fail": "不通過", "inconclusive": "判定不能（データ不足）"}[r["decision"]]
    print(f"ゲート{label}: {a.metric} の前回との差（95% 区間）を非劣性マージン {a.margin:g} で判定")
    for pid, v in r["profiles"].items():
        ci = "—" if v["ci"] is None else f"[{v['ci'][0]:+.3f}, {v['ci'][1]:+.3f}]"
        est = "—" if v["estimate"] is None else f"{v['estimate']:+.3f}"
        print(f"  {pid}: 差 {est} {ci}（タスク {v['n_tasks']} 件、最低 {a.min_tasks} 件。改善 {v['improved']}・悪化 {v['regressed']}、"
              f"符号検定 p={v['sign_p']:.3f}）→ {v['decision']}")
    for p in r["problems"]:
        print(f"  - 止める理由: {p}")
    if r["regressions"]:
        print("  前回より下がったタスク（参考）:")
        for p in r["regressions"]:
            print(f"    - {p}")
    return GATE_EXIT[r["decision"]]


PROMOTE_EXIT = {"promote": 0, "reject": 1, "inconclusive": 3}


def _read_jsonl(path: Path) -> list[dict]:
    """JSONL の dict の行だけを返す（ないファイルは空）。読めないファイルは止める（空とみなすと数え漏れるため）。"""
    rows = []
    if path.is_file():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise SpecError(f"{path} を読めません: {e}") from e
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def cmd_promote(a) -> int:
    """候補（--candidate）を現行（--incumbent）と同じ実行の中で比べ、昇格してよいかを promote（0）/ reject（1）/ inconclusive（3）で返す。
    --objective success は成功率が上がったときだけ、efficiency は成功率が許容幅の中で費用がはっきり下がったときだけ昇格する。"""
    if not 0 < a.alpha < 1:
        raise SpecError("--alpha は 0 より大きく 1 未満（例: 0.05）")
    if a.max_regressions < 0:
        raise SpecError("--max-regressions は 0 以上")
    if a.min_tasks < 2:
        raise SpecError("--min-tasks は 2 以上")
    if a.comparisons is not None and a.comparisons < 1:
        raise SpecError("--comparisons は 1 以上")
    if not 0 <= a.min_improvement < 1:
        raise SpecError("--min-improvement は 0 以上 1 未満（区間の下端がこれを超えたら改善とみなす）")
    if a.objective == "efficiency":
        if a.margin is None:
            raise SpecError("--objective efficiency には --margin（成功率の許容幅。結果を見る前に決める。例 0.05）が要ります")
        if not 0 <= a.margin < 1:
            raise SpecError("--margin は 0 以上 1 未満")
        if a.min_improvement:
            raise SpecError("--min-improvement は --objective success のときだけ使います（efficiency は --margin で決める）")
        if a.alpha >= 0.5:
            raise SpecError("--objective efficiency の --alpha は 0.5 未満（片側の区間を 1 − 2α/m の信頼度で作るため）")
    elif a.margin is not None or a.anchor or a.efficiency_metric is not None:
        raise SpecError("--margin・--anchor・--efficiency-metric は --objective efficiency のときだけ使います")
    run_dir = Path(a.run)
    recs, summary = load_run(run_dir)
    meta = summary.get("meta", {})
    notes = []
    ledger = Path(a.holdout_log) if a.holdout_log else run_dir.parent / HOLDOUT_LEDGER
    try:
        rows = _read_jsonl(ledger)
    except SpecError as e:
        if a.comparisons is None:  # 評価済みの候補の数を台帳から数えるなら、読めない台帳は止める（数え漏れるため）
            raise
        rows = []
        notes.append(f"{e}（--comparisons を指定しているので続けます。別の目的での判定済みかは確かめられません）")
    m = a.comparisons
    if m is None:
        hold = {t: str(v.get("hash")) for t, v in meta.get("tasks", {}).items() if v.get("split") == "holdout"}
        inc_meta = meta.get("profiles", {}).get(a.incumbent) or {}
        m = holdout_comparisons(rows, hold, inc_meta.get("harness_hash") or inc_meta.get("hash"))
        if not ledger.is_file():
            notes.append(f"holdout 利用台帳 {ledger} がないため、評価済みの候補の数を 1 とします（--comparisons で指定できます）")
        elif hold and not any(r.get("run_id") == meta.get("run_id") and "tasks" in r for r in rows):
            notes.append(f"この実行（{meta.get('run_id')}）が holdout 利用台帳 {ledger} にありません。別の --out で実行した分は数えていないため、"
                         "評価済みの候補の数が少なく出ている可能性があります（--holdout-log か --comparisons で指定してください）")
    # 同じ実行を目的を変えて何度も判定すると、通る方を選べてしまう。別の目的で判定済みなら評価済みの候補を 1 つ多く数える
    others = sorted({str(r["promote"].get("objective")) for r in rows if r.get("run_id") == meta.get("run_id")
                     and isinstance(r.get("promote"), dict)} - {a.objective})
    if others:
        m = max(1, m) + 1
        notes.append(f"この実行は別の目的（{', '.join(others)}）でも判定済みです。通る方を選べないよう、評価済みの候補を 1 つ多く数えました。"
                     "目的は holdout を実行する前に決めてください")
    split = None if a.any_split else "holdout"
    if a.objective == "efficiency":
        r = promote_efficiency(summary, recs, a.candidate, a.incumbent, a.metric, a.alpha, a.margin, a.max_regressions,
                               a.min_tasks, m, split, a.hard_category or (), a.efficiency_metric or "cost_usd", a.anchor)
    else:
        r = promote(summary, recs, a.candidate, a.incumbent, a.metric, a.alpha, a.min_improvement, a.max_regressions,
                    a.min_tasks, m, split, a.hard_category or ())
    r["notes"] = notes
    (run_dir / "promote.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    try:  # 台帳には id と結果だけを書く（依頼の中身は書かない）。holdout の数え方（holdout_comparisons）はこの行を読まない
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now().astimezone().isoformat(), "run_id": meta.get("run_id"),
                                "promote": {"objective": a.objective, "candidate": a.candidate, "incumbent": a.incumbent,
                                            "decision": r["decision"]}}, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"注意: holdout 利用台帳 {ledger} に判定を記録できません: {e}")
    label = {"promote": "昇格", "reject": "見送り", "inconclusive": "判定不能（データ不足・有意でない）"}[r["decision"]]
    what = f"{a.candidate} − {a.incumbent} の {a.metric}{'（配布物がないと通らない判定を除いた値）' if r['comparable_metric'] else ''}"
    if a.objective == "efficiency":
        _print_efficiency(a, r, label, what)
    else:
        _print_success(a, r, label, what)
    ctx = r.get("context_tokens_delta")
    if ctx is not None:
        print(f"  開始時の文脈の差: {ctx:+,.0f} トークン（配布物が毎回の会話に足す固定費の増減）")
    for p in r["problems"]:
        print(f"  - 見送る理由: {p}")
    for n in notes:
        print(f"  注意: {n}")
    print(f"記録: {run_dir / 'promote.json'}")
    return PROMOTE_EXIT[r["decision"]]


def _print_success(a, r: dict, label: str, what: str) -> None:
    ci = "—" if r["ci"] is None else f"[{r['ci'][0]:+.3f}, {r['ci'][1]:+.3f}]"
    est = "—" if r["estimate"] is None else f"{r['estimate']:+.3f}"
    print(f"昇格判定 {label}: {what}")
    print(f"  差 {est} {ci}（タスク {r['n_tasks']} 件、最低 {a.min_tasks} 件。区間の下端が {a.min_improvement:g} を超えること）")
    print(f"  改善 {len(r['improved'])}・悪化 {len(r['regressed'])}・同じ {r['tied']}、符号検定 p={r['sign_p']:.4f}"
          f"（α {a.alpha:g} ÷ 評価済みの候補 {r['comparisons']} = {r['alpha_adjusted']:.4f} 以下で有意）")
    if r["one_sided_tasks"]:
        print(f"  片側だけ値のあるタスク: {r['one_sided_tasks'][:5]}（試行がすべて除外された・結果にない。悪化が隠れうるので昇格にはしません）")
    if any(r["cached_trials"].values()):
        print(f"  キャッシュの試行: {r['cached_trials']}（別の時点の結果が混ざるため昇格にはしません。holdout は --no-cache 相当で実行し直してください）")
    nz = r["noise"]
    if nz["n_tasks"]:
        print(f"  現行の雑音幅: 同じ配布物の試行を 2 分割した差から換算した 95% 範囲 [{nz['low']:+.3f}, {nz['high']:+.3f}]（{nz['n_tasks']} タスク。目安）")
    else:
        print("  現行の雑音幅: 算出できません（各タスク 2 試行以上が必要。--trials 3 以上を推奨）")
    cp = r.get("cost_per_pass_delta_usd")
    if cp is not None:
        print(f"  合格 1 件あたりの費用の差: {cp:+.4f} USD" + ("（候補の方が高い。成功率だけでなく費用も確かめてください）" if cp > 0 else ""))
    tk = r["input_tokens_per_trial"]
    if tk["candidate"] is not None and tk["incumbent"] is not None:
        print(f"  1 試行あたりの入力側トークン: 候補 {tk['candidate']:.0f} ／ 現行 {tk['incumbent']:.0f}（常時読み込まれる指示が増えるとここが増える）")


def _print_efficiency(a, r: dict, label: str, what: str) -> None:
    rng = lambda c: "—" if c is None else f"[{c[0]:+.3f}, {c[1]:+.3f}]"
    sv = "—" if r["relative_saving"] is None else f"{r['relative_saving']:.1%}"
    print(f"効率の昇格判定 {label}: {what} が許容幅 {a.margin:g} の中で、費用（{r['efficiency_metric']}）がはっきり下がったか")
    print(f"  成功率の差 {'—' if r['success_estimate'] is None else format(r['success_estimate'], '+.3f')} "
          f"{rng(r['success_ci'])}（信頼度 {r['confidence']:.1%}。下端が −{a.margin:g} 以上であること。タスク {r['n_tasks']} 件、最低 {a.min_tasks} 件）")
    print(f"  費用の削減 {sv}（タスクごとの比 log(候補/現行) {rng(r['log_cost_ratio_ci'])}。上端が 0 未満であること）")
    print(f"  安くなった {len(r['cheaper'])}・高くなった {len(r['costlier'])}、符号検定 p={r['cost_sign_p']:.4f}"
          f"（α {a.alpha:g} ÷ 評価済みの候補 {r['comparisons']} = {r['alpha_adjusted']:.4f} 以下で有意）。成功率が悪化したタスク {len(r['regressed'])}")
    if r["anchor"]:
        print(f"  基準 {r['anchor']} との成功率の差 {rng(r['anchor_ci'])}（下端が −{a.margin:g} 以上・タスク {r['anchor_n_tasks']} 件が"
              f"最低 {a.min_tasks} 件以上であること）")
        if r["anchor_one_sided_tasks"]:
            print(f"  基準にないタスク: {r['anchor_one_sided_tasks'][:5]}（悪化が隠れうるので昇格にはしません）")
    if r["unknown_cost_tasks"]:
        print(f"  費用の分からないタスク: {r['unknown_cost_tasks'][:5]}（時間切れ・異常終了の試行がある。昇格にはしません）")
    if r["hint"]:
        print(f"  {r['hint']}")
    if r["one_sided_tasks"]:
        print(f"  片側だけ値のあるタスク: {r['one_sided_tasks'][:5]}（悪化が隠れうるので昇格にはしません）")
    if any(r["cached_trials"].values()):
        print(f"  キャッシュの試行: {r['cached_trials']}（別の時点の結果が混ざるため昇格にはしません）")


def cmd_doctor(a) -> int:
    """環境検証。CLI の版と経路の変数を確かめ（費用 0）、--live でプロファイルごとに最小の試行を 1 回だけ実行する。"""
    print(f"harness-eval {__version__} / Python {sys.version.split()[0]} / PyYAML {yaml.__version__}")
    profiles = load_profiles(a.profiles)
    from .adapters import VERIFIED_VERSIONS, get_adapter, older_than_verified
    from .runner import cli_version
    static_ok = True
    for p in profiles:
        v = cli_version(get_adapter(p.agent, p))
        print(f"[{p.id}] {p.agent}: {v or '見つかりません'}（billing: {p.billing}）")
        static_ok &= v is not None
        if older_than_verified(p.agent, v):
            verified = ".".join(map(str, VERIFIED_VERSIONS[p.agent]))
            print(f"  注意: 起動フラグと出力形式を確認した版（{verified}）より古い CLI です。--live で実際に動くか確かめてください")
        chosen, inherited = route_variables(p, dict(os.environ))
        print(f"  経路: プロファイルで決めた変数 {chosen if chosen else 'なし（CLI の既定: ログイン済みの認証）'}")
        missing = missing_inherited(p, dict(os.environ))
        if missing:
            static_ok = False
            print(f"  NG: inherit_env で宣言した {missing} が設定されていません（このままでは試行に渡らず、トークンならログインできません）。同じ端末で export してから実行してください")
        if inherited:
            print(f"  注意: 親の環境にある経路の変数 {inherited} は宣言されていないので試行に渡しません（値は表示しません。環境変数は許可リスト）。"
                  "親の値を使うならプロファイルの inherit_env に名前だけ書いてください（値は書かない）")
        dropped = dropped_vars(p, dict(os.environ))
        if dropped:
            print(f"  注意: 親の環境にある {dropped} は試行に渡しません。組織で意図して設定したもの（クライアント証明書など）なら inherit_env に書いてください")
        gw_missing = missing_gateway_models(p, dict(os.environ))
        if gw_missing:
            print(f"  注意: ANTHROPIC_BASE_URL が使われていますが {gw_missing} が env にも inherit_env にもありません。"
                  "ハーネス内のモデル別名（opus 等）が解決できず、ハーネス側だけが不利になり得ます（親の環境にあるなら inherit_env に名前だけ並べてください）")
        mode = sandbox_mode(p)
        if mode == "bwrap":
            problem = bwrap_problem()
            static_ok &= problem is None
            print(f"  隔離: bwrap（{'使えます' if problem is None else 'NG: ' + problem + '。入れるか、sandbox: off と書く'}）")
        else:
            print("  隔離: " + ("なし（sandbox: off。結果に記録され、verdict が警告します）" if mode == "off"
                              else "なし（bwrap は Linux だけ。試行の外を見た形跡の検査だけ行います）"))
        if p.copy_credentials or p.credentials == "in_place":
            in_place = p.credentials == "in_place"
            src = source_path(p.agent)
            label = "認証（in_place）" if in_place else "認証の複製"
            print(f"  {label}: {describe_credentials(inspect_credentials(p.agent, src)) if src else '対象外'}")
            msg = credentials_preflight(p.agent, src, in_place=in_place) if src else None
            if msg:
                static_ok = False
                print(f"  NG: {msg}")
    leaks = ancestor_instructions(Path(a.out))
    if leaks:
        static_ok = False
        print(f"NG: {_ancestor_message(leaks)}")
    if not a.live:
        print("（--live を付けると、隔離環境で認証・配布物の読み込みを実際に確認します。1 プロファイルあたり 1 回の最小呼び出し）")
        return 0 if static_ok else 1
    probe = Task(id="doctor-probe", prompt="Reply with exactly: OK", path=Path("doctor.yaml").resolve(),
                 max_turns=1, timeout_s=180, graders=[Grader("regex", {"pattern": r"\bOK\b"})])
    opt = RunOptions(trials=1, llm=False, use_cache=False, keep="none", log=lambda s: None,
                     ledger=Path(a.out) / "spend.jsonl")  # doctor の費用も月の実績に入れる
    runner = Runner([probe], profiles, opt, Path(a.out) / "_doctor")
    run_dir, recs, _ = runner.run()
    ok = static_ok
    for r in recs:
        status = "OK" if r.passed else f"NG ({(r.error or {}).get('type', 'score=' + str(r.score))}: {(r.error or {}).get('message', '')[:200]})"
        ok &= bool(r.passed)
        print(f"\n[{r.profile_id}] 最小試行: {status} ／ モデル {r.meta.get('model')} ／ 費用 {r.cost_usd}")
        for key, label in (("loaded_skills", "スキル"), ("loaded_plugins", "プラグイン"), ("mcp_servers", "MCP")):
            items = r.meta.get(key)
            if items is not None:
                print(f"  読み込まれた{label} ({len(items)}): {', '.join(items)[:600]}")
        miss = (r.effective or {}).get("missing") or {}
        rec_path = (Path(r.trial_dir) / "effective_config.json") if r.trial_dir else None
        for kind, names in miss.items():
            if names:
                ok = False
                where = rec_path if rec_path else "effective_config.json"
                print(f"  NG: 置いたのに読み込まれなかった {kind}: {', '.join(names)}（置き場所・frontmatter を確認。{where}）")
        for note in (r.effective or {}).get("misplaced") or []:
            print(f"  注意: {note}")
    if ok:
        shutil.rmtree(run_dir, ignore_errors=True)
    else:
        print(f"記録: {run_dir}（読み込みの差がある試行の effective_config.json を残しています）")
    return 0 if ok else 1


def cmd_calibrate(a) -> int:
    """LLM 判定と人手ラベルの一致率。labels.yaml: [{task, profile, trial, grader: <番号>, label: PASS|FAIL}]"""
    recs, _ = load_run(Path(a.run))
    idx = {(r.task_id, r.profile_id, r.trial): r for r in recs}
    labels = yaml.safe_load(Path(a.labels).read_text(encoding="utf-8")) or []
    n = agree = 0
    conf: dict[str, int] = {}
    for i, lb in enumerate(labels):
        r = idx.get((lb["task"], lb["profile"], int(lb["trial"])))
        if r is None:
            print(f"  labels[{i}]: 該当する試行がありません")
            continue
        gi = int(lb["grader"])
        if not 0 <= gi < len(r.grader_results):
            print(f"  labels[{i}]: grader {gi} がありません（0〜{len(r.grader_results) - 1}）")
            continue
        g = r.grader_results[gi]
        if g["type"] != "llm" or g["status"] in ("not_run", "skipped_prior_fail"):
            print(f"  labels[{i}]: LLM 判定が実行されていません（{g['status']}）")
            continue
        human = str(lb["label"]).lower()
        n += 1
        agree += g["status"] == human
        key = f"人手={human} / LLM={g['status']}"
        conf[key] = conf.get(key, 0) + 1
    if not n:
        print("比較できるラベルがありません")
        return 1
    print(f"一致率: {agree}/{n} = {agree / n:.0%}（UNKNOWN は不一致として数える）")
    for k2, v in sorted(conf.items()):
        print(f"  {k2}: {v}")
    return 0


def cmd_harvest(a) -> int:
    """セッション履歴から実際の依頼を集め、架空の内容に置き換えたタスクの下書きを作る。"""
    from .adapters import ClaudeAdapter
    from .harvest import default_sources, harvest
    from .runner import append_spend
    if a.per_session < 1:
        raise SpecError("--per-session は 1 以上")
    profile = None
    if a.profile:
        profile = load_profiles([a.profile])[0]
        if profile.agent != "claude_code":
            raise SpecError("--profile は claude_code のプロファイル（書き換えは Claude Code で行う）")
    sources = [Path(s) for s in a.source] if a.source else default_sources()
    run_id = "harvest-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    s = harvest(sources, Path(a.out), a.limit, ClaudeAdapter(profile, a.executable).exe, a.model or None, profile, a.dry_run,
                print, lambda usd: append_spend(Path(a.ledger), usd, run_id, "claude_code", profile.billing if profile else "api"),
                per_session=a.per_session, skip_context_first=a.skip_context_first)
    if a.dry_run:
        print("（--dry-run: 書き換え・書き出しはしていません。依頼の本文は表示しません）")
        return 0
    if s["written"]:
        print(f"\n下書き {len(s['written'])} 件: {Path(a.out) / 'tasks'}（使う前に内容を確認してください）")
    if s["skipped"]:
        print("見送り: " + "、".join(f"{k} {v} 件" for k, v in s["skipped"].items()))
    print(f"次: python -m harness_eval validate --tasks {Path(a.out) / 'tasks'} --profiles <プロファイル>")
    return 0


IMPROVE_LABEL = {0: "候補を作りました", 1: "事前検査で見送り", 2: "中止", 3: "改善の材料がありません"}


def cmd_improve(a) -> int:
    """train の失敗から、改善役（読み取りだけの claude -p）に配布物の変更項目を作らせる。0 候補あり / 1 見送り / 2 中止 / 3 材料なし。"""
    from .adapters import ClaudeAdapter
    from .improve import ImproveOptions, improve
    from .runner import append_spend
    from .spec import ID_RE
    profile = load_profiles([a.profile])[0]
    auth = load_profiles([a.auth_profile])[0] if a.auth_profile else profile
    if auth.agent != "claude_code":
        raise SpecError("改善役は Claude Code で動かします。--auth-profile に認証を借りる claude_code のプロファイルを指定してください")
    if not ID_RE.match(a.candidate_id) or a.candidate_id == profile.id:
        raise SpecError(f"--candidate-id は英数字・_・.・- の id で、現行（{profile.id}）とは別の名前にします")
    if a.max_growth_chars < 0 or a.retries < 0:
        raise SpecError("--max-growth-chars と --retries は 0 以上")
    run_dir = Path(a.run)
    o = ImproveOptions(run_dir=run_dir, profile=profile, tasks=load_tasks(a.tasks), holdout_outs=[Path(h) for h in a.holdout_out],
                       out=Path(a.out), exe=ClaudeAdapter(auth, a.executable).exe, auth=auth, model=a.model or None,
                       candidate_id=a.candidate_id, max_growth=a.max_growth_chars,
                       previous=Path(a.previous) if a.previous else None, max_turns=a.max_turns, timeout_s=a.timeout_s,
                       retries=a.retries, goal=a.goal)
    ledger = Path(a.ledger) if a.ledger else run_dir.parent / "spend.jsonl"
    run_id = "improve-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    code, r = improve(o, print, lambda usd: append_spend(ledger, usd, run_id, "claude_code", auth.billing))
    prev = r.get("previous")
    if prev:
        rate = "—" if prev["hit_rate"] is None else f"{prev['hit_rate']:.0%}"
        print(f"前回の予想: 直ったタスク {len(prev['fixed'])}・直らなかった {len(prev['not_fixed'])}（的中率 {rate}）"
              + ("" if prev["same_harness"] else "。注意: この実行は前回の候補とは別の配布物の結果です"))
    for d in r.get("deltas", []):
        state = "適用" if d["applied"] else f"適用できず（{d['why']}）"
        print(f"  {d['id']} [{d['kind']}] {d['op']} {d['file']}: {state}。直る予想 {d['fixes'] or 'なし'}")
    for p in r.get("precheck", {}).get("problems", []):
        print(f"  - 見送る理由: {p}")
    calls = f"呼び出し {len(r['attempts'])} 回、" if r.get("attempts") else ""
    print(f"改善役: {IMPROVE_LABEL[code]}（{calls}費用 {r.get('cost_usd')}、権限で止められた読み取り {r.get('permission_denials', 0)} 回）")
    if code == 0:
        print(f"候補: {Path(a.out) / 'harness'}（中身を確かめてから評価してください）")
        print(f"  dev の足切り（現行と同じ id）: {r['profiles']['dev']}")
        print(f"  holdout の昇格判定（id: {a.candidate_id}）: {r['profiles']['holdout']}")
        for s, v in r.get("skills", {}).items():
            print(f"  スキル {s} の比較（なし／説明文だけ／説明文＋本文）: {', '.join(v.values())}")
    if Path(a.out, "improve.json").is_file():
        print(f"記録: {Path(a.out) / 'improve.json'}")
    return code


def cmd_skill_variants(a) -> int:
    """スキルを「なし／説明文だけ／説明文＋本文」の 3 つのプロファイルにする（同じ実行で比べるため）。"""
    from .candidate import materialize, write_skill_variants
    profile = load_profiles([a.profile])[0]
    out = Path(a.out)
    if out.exists() and any(out.iterdir()):
        raise SpecError(f"{out} は空ではありません")
    harness = out / "harness"
    materialize(profile, harness)
    for s in a.skill:
        if not (harness / "skills" / s / "SKILL.md").is_file():
            raise SpecError(f"{profile.path} の配布物にスキル {s}（skills/{s}/SKILL.md）がありません")
        paths = write_skill_variants(harness, s, profile, a.id_prefix or profile.id, out)
        print(f"スキル {s}: " + "、".join(f"{k} → {v}" for k, v in paths.items()))
    print(f"次: python -m harness_eval run --tasks <タスク> --profiles {out / 'skills' / a.skill[0]} --out <結果>（3 つを同じ実行で比べる）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness-eval", description="Claude Code / Codex ハーネスの評価")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(sp, need_profiles=True):
        sp.add_argument("--tasks", nargs="+", required=True, help="タスク YAML（ファイルまたはディレクトリ）")
        sp.add_argument("--profiles", nargs="+", required=need_profiles, default=[], help="プロファイル YAML")

    def rulesopts(sp):
        sp.add_argument("--candidate", help="結論を出す候補のプロファイル id（既定: ベースライン以外のすべて）")
        sp.add_argument("--control-tag", action="append", help="このタグのタスクは対照（後退していないことだけを見る。複数可）")
        sp.add_argument("--rules", help="判定規則の YAML（floor・ceiling・min_tasks・min_trials_per_task・min_effect・max_error_rate・"
                                        "min_calibration_agreement など。run では事前登録される）")

    def runopts(sp):
        sp.add_argument("--trials", type=int, default=1, help="1 組あたりの試行回数（スモーク 1、フル 3 を推奨）")
        sp.add_argument("--k", type=int, help="pass^k の k（既定: --trials と同じ）")
        sp.add_argument("--tag", action="append", help="このタグを持つタスクだけ（複数可）")
        sp.add_argument("--include-sample-harness", action="store_true",
                        help="既定で除外される sample-harness タグのタスクも含める（同梱サンプルのハーネス評価用）")
        sp.add_argument("--task", action="append", help="このタスク id だけ（複数可）")
        sp.add_argument("--split", action="append", choices=[*SPLITS, NO_SPLIT],
                        help="この分割のタスクだけ（複数可。none は分割なし）。holdout は他と混ぜられない")
        sp.add_argument("--jobs", type=int, default=1, help="並列数（既定 1。レート制限に注意）")
        sp.add_argument("--no-llm", action="store_true", help="LLM 判定を実行しない（スモーク用）")
        sp.add_argument("--tier", choices=["dev", "decisive"], default="dev",
                        help="判定役の段階。dev（既定）: 中位モデル（sonnet / gpt-6.2-sol）1 回・LLM 判定が効いた結論は暫定。"
                             "decisive: 強いモデル（opus / gpt-6.2-astra）3 回・両系統一致。採用・マージ判断（verdict）はこちらが必要")
        sp.add_argument("--judge-agent", choices=["claude_code", "codex"],
                        help="判定役の系統を 1 つに固定する（既定: 評価対象の別系統。decisive で両方の CLI があれば両系統の一致を要求）")
        sp.add_argument("--judge-model", action="append",
                        help="判定モデルの上書き（MODEL または 系統=MODEL。複数可。既定は段階のモデル）")
        sp.add_argument("--judge-votes", type=int, help="1 系統あたりの判定回数（既定: dev 1 / decisive 3。多数決）")
        sp.add_argument("--allow-weak-judge", action="store_true",
                        help="段階が求める強さ未満の判定モデル（haiku など）を許す（レポートに「弱い判定役」。結論は採用判断に使えない）")
        sp.add_argument("--judge-family", action="append", choices=["claude_code", "codex"],
                        help="判定役に使ってよい系統（既定: CLI が見つかった系統すべて）")
        sp.add_argument("--calibration-items", type=int, default=6,
                        help="判定役の校正に使う項目数（calibration のあるタスクの出力から。既定 6）")
        sp.add_argument("--judge-executable", nargs="+", help="判定に使う CLI の実行ファイル（--judge-agent の系統。なければ claude）")
        sp.add_argument("--judge-codex-executable", nargs="+", help="判定に使う codex の実行ファイル")
        rulesopts(sp)
        sp.add_argument("--max-cost-usd", type=float, help="この実行全体の費用上限（到達後の試行は未実行）")
        sp.add_argument("--monthly-budget-usd", type=float, help="月の予算。--out 配下の今月の実績を引いた残りをこの実行の上限にする")
        sp.add_argument("--retry-infra", type=int, default=1, help="レート制限・過負荷で落ちた試行の再試行回数")
        sp.add_argument("--retry-wait-s", type=float, default=20.0, help="再試行までの待ち秒数（回数に比例して延びる）")
        sp.add_argument("--judge-profile", action="append", metavar="[系統=]プロファイル",
                        help="LLM 判定の認証・環境変数（env / copy_credentials / credentials: in_place / executable）を借りるプロファイル。"
                             "実行のプロファイルの id か、実行に使わない YAML のパス（判定役の認証だけ借りる。配布物は使わない）。"
                             "系統ごとに `codex=path.yaml`・`claude_code=path.yaml` と書ける（複数可）。"
                             "既定: 判定エージェントと同じ種類の --baseline、なければ最初の同種プロファイル")
        sp.add_argument("--trust-judge-input", action="store_true",
                        help="credentials: in_place の判定に渡す出力が信頼できると宣言する（実の認証ディレクトリを指す判定 CLI のツールを、"
                             "ハーネスは止められないため。信頼できない出力の判定には使わない）")
        sp.add_argument("--no-cache", action="store_true", help="キャッシュを使わず全試行を実行")
        sp.add_argument("--cache-dir", default=".harness-eval-cache")
        sp.add_argument("--keep", choices=["all", "failed", "none"], default="failed", help="作業ディレクトリを残す範囲（none は生ログも消す）")
        sp.add_argument("--baseline", help="Δ の基準にするプロファイル id")
        sp.add_argument("--seed", type=int, default=0, help="プロファイルの実行順・LLM 判定の順番・校正項目の選び方を決める乱数の種（同じ値なら同じ順）")
        sp.add_argument("--allow-ancestor-instructions", action="store_true",
                        help="--out より上に CLAUDE.md・AGENTS.md・.claude/ などがあっても実行する（結果に記録。比較は汚れうる）")
        sp.add_argument("--out", default="results", help="結果の出力先")

    sp = sub.add_parser("validate", help="YAML の検証と設計ルールの警告")
    common(sp)
    sp.add_argument("--selftest", action="store_true",
                    help="正解例（references/）があるタスクで、採点スクリプトを含む判定が正解例で通り何もしなければ落ちるかを実行して確かめる"
                         "（harvest の下書きを人が確認したあとに使う）")
    sp.set_defaults(fn=cmd_validate)
    sp = sub.add_parser("plan", help="実行前の見積もり（呼び出し回数・キャッシュ・概算費用）")
    common(sp)
    runopts(sp)
    sp.set_defaults(fn=cmd_plan)
    sp = sub.add_parser("run", help="評価を実行してレポートを出力")
    common(sp)
    runopts(sp)
    sp.set_defaults(fn=cmd_run)
    sp = sub.add_parser("report", help="既存の結果から HTML レポートを作り直す")
    sp.add_argument("run")
    sp.add_argument("--baseline")
    sp.set_defaults(fn=cmd_report)
    sp = sub.add_parser("gate", help="前回結果と比べたリリース判定（終了コード 0 通過 / 1 不通過 / 3 判定不能）")
    sp.add_argument("--current", required=True)
    sp.add_argument("--previous", required=True)
    sp.add_argument("--metric", default="pass_hat_k", choices=["pass_hat_k", "pass_at_1", "mean_score"])
    sp.add_argument("--margin", type=float, required=True,
                    help="非劣性マージン: 許容する悪化の大きさ（例 0.05）。結果を見る前に、業務への影響から決めておく")
    sp.add_argument("--min-tasks", type=int, default=10,
                    help="判定に必要な比較できたタスク数（既定 10。少ないと区間が狭く出すぎるため判定不能にする）")
    sp.add_argument("--max-regressions", type=int,
                    help="悪化してよいタスクの数（回帰予算）。超えたら不通過。結果を見る前に決める（既定: 数えない）")
    sp.add_argument("--hard-category", action="append",
                    help=f"1 件でもあれば不通過にする失敗分類を追加（複数可。{list(HARD_CATEGORIES)} は常に含む）")
    sp.set_defaults(fn=cmd_gate)

    sp = sub.add_parser("promote", help="候補の配布物を現行と比べた昇格判定（終了コード 0 昇格 / 1 見送り / 3 判定不能）")
    sp.add_argument("--run", required=True, help="候補と現行を同じ holdout で実行した結果のフォルダ")
    sp.add_argument("--candidate", required=True, help="候補のプロファイル id")
    sp.add_argument("--incumbent", required=True, help="現行のプロファイル id")
    sp.add_argument("--metric", default="pass_at_1", choices=["pass_at_1", "pass_hat_k", "mean_score"])
    sp.add_argument("--max-regressions", type=int, required=True,
                    help="悪化してよいタスクの数（回帰予算）。結果を見る前に決める（例 0）")
    sp.add_argument("--alpha", type=float, default=0.05, help="有意水準（評価済みの候補の数で割って使う。既定 0.05）")
    sp.add_argument("--min-improvement", type=float, default=0.0, help="区間の下端がこれを超えたら改善とみなす（既定 0）")
    sp.add_argument("--min-tasks", type=int, default=MIN_HOLDOUT_TASKS,
                    help=f"判定に必要な比較できたタスク数（既定 {MIN_HOLDOUT_TASKS}）")
    sp.add_argument("--comparisons", type=int,
                    help="この holdout で評価済みの候補の数（既定: holdout 利用台帳から数える）")
    sp.add_argument("--holdout-log", help=f"holdout 利用台帳（既定: 結果フォルダの親の {HOLDOUT_LEDGER}）")
    sp.add_argument("--any-split", action="store_true", help="holdout 以外のタスクでも判定する（試験用。昇格の根拠にはしない）")
    sp.add_argument("--objective", choices=["success", "efficiency"], default="success",
                    help="success: 成功率が上がったら昇格（既定）／ efficiency: 成功率が許容幅の中で費用がはっきり下がったら昇格。holdout の実行前に決める")
    sp.add_argument("--margin", type=float, help="efficiency で許す成功率の悪化の幅（必須。例 0.05）")
    sp.add_argument("--efficiency-metric", choices=sorted(EFFICIENCY_METRICS),
                    help="efficiency で比べる費用（cost_usd: エージェントの費用。判定の費用は含めない。既定／ tokens: トークン数）")
    sp.add_argument("--anchor", help="efficiency で成功率が劣ってはいけない、もう 1 つの基準のプロファイル id（同じ実行の中。"
                                     "効率の昇格を重ねて成功率が少しずつ下がるのを防ぐ）")
    sp.add_argument("--hard-category", action="append",
                    help=f"1 件でもあれば見送る失敗分類を追加（複数可。{list(HARD_CATEGORIES)} は常に含む）")
    sp.set_defaults(fn=cmd_promote)
    sp = sub.add_parser("doctor", help="環境検証（CLI・認証・配布物の読み込み）")
    sp.add_argument("--profiles", nargs="+", required=True)
    sp.add_argument("--live", action="store_true", help="最小の試行を実際に 1 回ずつ実行する")
    sp.add_argument("--out", default="results")
    sp.set_defaults(fn=cmd_doctor)
    sp = sub.add_parser("harvest", help="セッション履歴の実際の依頼から、架空化したタスクの下書きを作る")
    sp.add_argument("--out", required=True, help="書き出し先（tasks/・fixtures/・checks/・references/ を作る）")
    sp.add_argument("--source", nargs="+", help="履歴の場所（既定: ~/.claude と ~/.codex。フォルダか履歴ファイル）")
    sp.add_argument("--limit", type=int, default=10, help="作る下書きの最大数（新しいセッションから。既定 10）")
    sp.add_argument("--per-session", type=int, default=1, metavar="N",
                    help="1 セッションから取る依頼の最大数（既定 1。各セッションの最初の依頼だけ）")
    sp.add_argument("--skip-context-first", action="store_true",
                    help="セッション先頭の依頼が前の文脈を指している（「さっきの続き」など）なら、その依頼を飛ばす")
    sp.add_argument("--model", default="sonnet", help="書き換えに使うモデル（既定 sonnet。空文字で CLI 既定）")
    sp.add_argument("--profile", help="認証（env・copy_credentials・executable）を借りる claude_code プロファイル YAML")
    sp.add_argument("--executable", nargs="+", help="書き換えに使う claude の実行ファイル")
    sp.add_argument("--ledger", default="results/spend.jsonl", help="費用台帳（run の --out と同じ場所を推奨）")
    sp.add_argument("--dry-run", action="store_true", help="件数だけ数える（書き換えない・費用 0）")
    sp.set_defaults(fn=cmd_harvest)
    sp = sub.add_parser("improve", help="train の失敗から改善役に配布物の候補を作らせる（終了コード 0 候補あり / 1 見送り / 2 中止 / 3 材料なし）")
    sp.add_argument("--run", required=True, help="現行の配布物で train だけを実行した結果のフォルダ（<--out>/<実行ID>）")
    sp.add_argument("--profile", required=True, help="改善する配布物（現行）のプロファイル YAML。install は {config_dir} への copy だけ")
    sp.add_argument("--tasks", nargs="+", required=True, help="タスク YAML（依頼文・採点スクリプト名・読ませない場所を知るため。改善役には見せない）")
    sp.add_argument("--holdout-out", nargs="+", required=True, help="holdout 専用の --out（改善役に読ませない）")
    sp.add_argument("--out", required=True, help="候補の書き出し先（空のフォルダ）")
    sp.add_argument("--auth-profile", help="改善役の認証・環境変数を借りる claude_code のプロファイル（既定: --profile）")
    sp.add_argument("--executable", nargs="+", help="改善役に使う claude の実行ファイル")
    sp.add_argument("--model", default="sonnet", help="改善役のモデル（既定 sonnet。空文字で CLI 既定）")
    sp.add_argument("--candidate-id", default="candidate", help="holdout 用プロファイルの id（既定 candidate）")
    sp.add_argument("--max-growth-chars", type=int, default=0,
                    help="常時読み込まれる指示を増やしてよい文字数（既定 0。超える候補は評価の前に見送る）")
    sp.add_argument("--previous", help="前回の improve.json。予想した「直るタスク」がこの実行で直ったかを確かめる")
    sp.add_argument("--max-turns", type=int, default=40)
    sp.add_argument("--timeout-s", type=int, default=1800)
    sp.add_argument("--goal", choices=["fix", "efficiency"], default="fix",
                    help="fix: train の失敗を直す（既定）／ efficiency: 成功率を落とさず、毎回読み込まれる量と迷いを減らす")
    sp.add_argument("--retries", type=int, default=1,
                    help="事前検査で見送ったとき、理由を返して作り直させる回数（既定 1。0 で作り直さない）")
    sp.add_argument("--ledger", help="費用台帳（既定: --run の親の spend.jsonl）")
    sp.set_defaults(fn=cmd_improve)
    sp = sub.add_parser("skill-variants", help="スキルを「なし／説明文だけ／説明文＋本文」の 3 つのプロファイルにする")
    sp.add_argument("--profile", required=True, help="スキルを含む配布物のプロファイル YAML")
    sp.add_argument("--skill", action="append", required=True, help="比べるスキルの名前（skills/<名前>。複数可）")
    sp.add_argument("--out", required=True, help="書き出し先（空のフォルダ）")
    sp.add_argument("--id-prefix", help="プロファイル id の頭（既定: 元のプロファイルの id）")
    sp.set_defaults(fn=cmd_skill_variants)
    sp = sub.add_parser("verdict", help="既存の結果を事前登録の規則で判定し直す（モデルは呼ばない。終了コード 0 IMPROVED / 1 REGRESSED / "
                                        "3 INCONCLUSIVE / 4 NO CHANGE / 5 暫定で採用不可）")
    sp.add_argument("run", help="結果のフォルダ（summary.json・trials.jsonl・あれば prereg.json）")
    sp.add_argument("--baseline", help="ベースラインのプロファイル id（既定: 事前登録 → 配布物なしのプロファイル）")
    rulesopts(sp)
    sp.add_argument("--json", action="store_true", help="結論を JSON で標準出力に出す（verdict.json にも保存）")
    sp.set_defaults(fn=cmd_verdict)
    sp = sub.add_parser("calibrate", help="LLM 判定と人手ラベルの一致率")
    sp.add_argument("run")
    sp.add_argument("--labels", required=True)
    sp.set_defaults(fn=cmd_calibrate)

    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        print("中断しました（この実行の集計・レポートは作られていません。trials.jsonl に途中までの記録があります）", file=sys.stderr)
        return 130
    except SpecError as e:
        print(f"定義エラー: {e}", file=sys.stderr)
        return 2
