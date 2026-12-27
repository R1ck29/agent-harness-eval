"""単一ファイルの HTML レポート（外部通信なし）。"""
from __future__ import annotations

import html
import json
from typing import Any

from .metrics import deltas
from .record import TrialRecord

CSS = """
:root{--bg:#fff;--fg:#1d1d1f;--mut:#6e6e73;--line:#e3e3e8;--card:#f7f7f9;--ok:#1a7f37;--ng:#c62828;--warn:#a15c00}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--fg:#ececf0;--mut:#9a9aa3;--line:#2c2c31;--card:#1c1c20;--ok:#56c271;--ng:#ff6b6b;--warn:#e0a03a}}
body{background:var(--bg);color:var(--fg);font:14px/1.55 -apple-system,"Segoe UI","Hiragino Sans","Meiryo",sans-serif;margin:0;padding:24px;max-width:1280px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}
.mut{color:var(--mut)}table{border-collapse:collapse;width:100%;margin:6px 0;font-variant-numeric:tabular-nums}
th,td{border-bottom:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}th{background:var(--card);font-weight:600;white-space:nowrap}
td.n{text-align:right}.ok{color:var(--ok);font-weight:600}.ng{color:var(--ng);font-weight:600}.warn{color:var(--warn)}
details{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 10px;margin:4px 0}
summary{cursor:pointer}code,pre{font-family:ui-monospace,Consolas,monospace;font-size:12px}pre{white-space:pre-wrap;word-break:break-all;margin:4px 0}
.wrap{overflow-x:auto}
"""


def _e(x: Any) -> str:
    return html.escape("" if x is None else str(x))


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def _usd(x: float | None) -> str:
    return "—" if x is None else f"${x:.4f}"


def _delta(x: float | None, pct: bool = True, lower_better: bool = False) -> str:
    if x is None:
        return "—"
    good = x < 0 if lower_better else x > 0
    cls = "ok" if good and abs(x) > 1e-9 else ("ng" if abs(x) > 1e-9 else "mut")
    txt = f"{x * 100:+.0f}pt" if pct else f"{x:+.4f}"
    return f'<span class="{cls}">{txt}</span>'


def _tokens_delta(x: float | None) -> str:
    """トークンの差（少ないほど良い）。"""
    if x is None:
        return "—"
    cls = "ok" if x < -0.5 else ("ng" if x > 0.5 else "mut")
    return f'<span class="{cls}">{x:+,.0f}</span>'


def _ci(ci: list[float] | None) -> str:
    return "" if not ci else f"<br><span class='mut'>[{ci[0] * 100:+.0f}, {ci[1] * 100:+.0f}]</span>"



def _rate(x: float | None, ci: list[float] | None, n: int) -> str:
    if x is None:
        return "<span class='mut'>—</span>"
    band = f"<br><span class='mut'>[{ci[0] * 100:.0f}, {ci[1] * 100:.0f}]</span>" if ci else ""
    return f"{x * 100:.0f}% <span class='mut'>(n={n})</span>{band}"


def _load_cell(hl: dict[str, Any]) -> str:
    if not hl.get("with_missing"):
        checked = hl.get("checked")
        return "<span class='mut'>—</span>" if not checked else f"<span class='ok'>0/{checked} 試行</span>"
    bits = []
    for kind, names in (hl.get("missing") or {}).items():
        bits.append(f"{kind}: " + ", ".join(f"{n} ({c})" for n, c in names.items()))
    return (f"<span class='ng'>{hl['with_missing']}/{hl['checked']} 試行</span>"
            + (f" {_e('; '.join(bits))}" if bits else ""))


def _trigger_and_load(P: dict[str, Any], k: int) -> list[str]:
    """pass@k・pass@1 の区間・スキルの呼び出し率／誤発火率・読み込みの検査（古い結果では — になる）。"""
    out = [f"<h2>反復・スキルの発火・読み込み</h2><div class='wrap'><table><tr><th>プロファイル</th><th class='n'>pass@{k}</th>"
           "<th class='n'>pass@1 の 95% 区間</th><th class='n'>呼び出し率</th><th class='n'>誤発火率</th><th>検出</th><th>読み込まれなかった部品</th></tr>"]
    warn = []
    for pid, s in P.items():
        t = s.get("trigger") or {}
        hl = s.get("harness_load") or {}
        ci = s.get("pass_at_1_ci")
        band = "—" if not ci else f"[{ci[0] * 100:.0f}, {ci[1] * 100:.0f}]"
        if hl.get("with_missing"):
            warn.append(pid)
        det = t.get("detection")
        out.append(
            f"<tr><td>{_e(pid)}</td><td class='n'>{_pct(s.get('pass_at_k'))}</td>"
            f"<td class='n'>{_e(band)}</td>"
            f"<td class='n'>{_rate(t.get('invocation_rate'), t.get('invocation_rate_ci'), t.get('positive') or 0)}</td>"
            f"<td class='n'>{_rate(t.get('false_trigger_rate'), t.get('false_trigger_rate_ci'), t.get('negative') or 0)}</td>"
            f"<td>{_e(det) if det else '—'}</td><td>{_load_cell(hl)}</td></tr>")
    out.append("</table></div>")
    out.append("<div class='mut'>pass@k は「k 回のうち少なくとも 1 回合格する」不偏推定（既存の pass^k とは別）。"
               "pass@1 の区間はタスク平均をブートストラップした 95% 区間。"
               "呼び出し率・誤発火率は skill_used 判定ごと（合否とは独立。Wilson の 95% 区間）。"
               "読み込まれなかった部品 = 置いたのに CLI が読み込まなかったスキルなど（試行の effective_config.json）。</div>")
    if warn:
        out.append(f"<div class='warn'>注意: {_e(', '.join(warn))} は、置いた部品の一部が CLI に読み込まれていない試行があります。"
                   "置き場所・frontmatter を確かめてください。</div>")
    return out


CONCLUSION_CLASS = {"IMPROVED": "ok", "REGRESSED": "ng", "INCONCLUSIVE": "warn", "NO CHANGE": "mut"}


def _judge_models_html(j: dict[str, Any]) -> str:
    base = _e(j.get("models"))
    actual = j.get("actual_models")
    return f"{base}（実ID: {_e(actual)}）" if actual else base


def _verdict_section(verdicts: list[dict[str, Any]] | None, usage: dict[str, Any] | None) -> list[str]:
    """冒頭: 結論（理由付き）・ベースライン合格率・差と区間・判定役の設定・妥当性チェック・トークンと費用（solver / judge 別）。"""
    out = ["<h2>結論</h2>"]
    if not verdicts:
        out.append("<div class='warn'>結論を出せません（ベースラインが決まりません。--baseline を指定するか "
                   "<code>python -m harness_eval verdict</code> を使ってください）</div>")
    for v in verdicts or []:
        cls = "warn" if v.get("provisional") else CONCLUSION_CLASS.get(v["conclusion"], "")
        ci = "—" if not v.get("ci") else f"[{v['ci'][0]:+.2f}, {v['ci'][1]:+.2f}]"
        d = "—" if v.get("delta") is None else f"{v['delta']:+.2f}"
        j = v.get("judge") or {}
        cal = j.get("calibration_rate")
        weak = j.get("weak_allowed") and any(x != "strong" for x in (j.get("strength") or {}).values()) and j.get("tier") != "dev"
        jtxt = ("LLM 判定なし（校正は不要）" if not j.get("llm") else
                f"段階 {_e(j.get('tier'))}・モデル {_judge_models_html(j)}・系統 {_e({a: p.get('families') for a, p in (j.get('plan') or {}).items()})}・"
                f"盲検 {'あり' if j.get('blind') else 'なし'}・{_e(j.get('votes'))} 回・校正一致率 {_pct(cal)}（{_e(j.get('calibration_items') or 0)} 件）"
                + ("・<span class='ng'>弱い判定役</span>" if weak else ""))
        out.append(f"<div style='font-size:20px;margin:8px 0'><b>{_e(v['candidate'])}</b> vs <b>{_e(v['baseline'])}</b>: "
                   f"<span class='{cls}'>{_e(v['label'])}</span></div><ul>")
        out += [f"<li>{_e(r)}</li>" for r in v["reasons"] + v.get("not_adoptable_reasons", [])]
        out.append("</ul><table>"
                   f"<tr><th>ベースライン合格率</th><td>{_pct(v.get('baseline_rate'))}（候補 {_pct(v.get('candidate_rate'))}）</td></tr>"
                   f"<tr><th>差（候補 − ベースライン）</th><td>{d} {ci}（{_pct(v.get('confidence'))} 区間。{_e(v.get('ci_method'))}）"
                   f"・タスク {_e(v.get('n_tasks'))} 件</td></tr>"
                   f"<tr><th>判定役</th><td>{jtxt}</td></tr>"
                   f"<tr><th>事前登録</th><td>{_e((v.get('prereg') or {}).get('status'))}（規則のハッシュ {_e(v.get('rules_hash'))}）</td></tr></table>")
        out.append("<details><summary>妥当性チェック</summary><table><tr><th>チェック</th><th>結果</th><th>内容</th></tr>")
        icon = {"ok": "ok", "fail": "ng", "warn": "warn", "provisional": "warn"}
        out += [f"<tr><td>{_e(c['id'])}</td><td class='{icon.get(c['status'], 'mut')}'>{_e(c['status'])}</td><td>{_e(c['message'])}</td></tr>"
                for c in v["checks"]]
        out.append("</table></details>")
    if usage:
        out.append("<h2>トークンと費用（この実行で呼んだ分・公開価格で換算）</h2><table><tr><th>役割</th><th class='n'>呼び出し</th>"
                   "<th class='n'>入力</th><th class='n'>キャッシュ読み</th><th class='n'>キャッシュ書き</th><th class='n'>出力</th>"
                   "<th class='n'>費用</th></tr>")
        for role, label in (("solver", "解く側（solver）"), ("judge", "判定側（judge）")):
            u = usage[role]
            unk = f"（不明 {u['cost_unknown']} 回）" if u.get("cost_unknown") else ""
            out.append(f"<tr><td>{label}</td><td class='n'>{u['calls']}</td>" + "".join(
                f"<td class='n'>{u[k]:,}</td>" for k in ("input", "cache_read", "cache_write", "output")) +
                f"<td class='n'>{_usd(u['cost_usd'])}{unk}</td></tr>")
        share = usage.get("judge_share")
        out.append(f"</table><div class='mut'>合計 {_usd(usage.get('total_cost_usd'))}・判定の割合 {_pct(share)}・判定キャッシュ "
                   f"{_e(usage['judge'].get('cache_hits', 0))} 回・価格 {_e(usage['prices']['fetched_at'])} "
                   f"{_e(', '.join(usage['prices']['sources'].values()))}</div>")
    return out


def _tools_line(tool_calls: list[dict[str, Any]]) -> str:
    """試行の詳細の tools 行。切り詰めの件数と、有無が分からない（Codex・旧記録）件数も添える。"""
    tools = ", ".join(c["name"] + ("!" if c.get("is_error") else "") for c in tool_calls)
    n_trunc = sum(1 for c in tool_calls if c.get("truncated") is True)
    n_unknown = sum(1 for c in tool_calls if not isinstance(c.get("truncated"), bool))
    if n_unknown:
        tools += f" （切り詰め {n_trunc} 件・不明 {n_unknown} 件）"
    elif n_trunc:
        tools += f" （切り詰め {n_trunc} 件）"
    return tools


def _problems_section(records: list[TrialRecord]) -> list[str]:
    """problem_report を on にした試行の、問題の報告（採点には使わない）。on の試行がなければ何も出さない。"""
    on = [r for r in records if isinstance((r.meta or {}).get("problems"), dict)]
    if not on:
        return []
    out = ["<h2>問題の報告（試行の中からの申告。報告ファイルは直接は採点・合否・結論に使わない）</h2><table><tr><th>プロファイル</th>"
           "<th class='n'>報告のあった試行</th><th class='n'>件数</th><th>読まなかった報告</th></tr>"]
    for pid in sorted({r.profile_id for r in on}):
        ps = [r.meta["problems"] for r in on if r.profile_id == pid]
        rejected = [p["rejected"] for p in ps if p.get("rejected")] + [f"無効: {p['disabled']}" for p in ps if p.get("disabled")]
        out.append(f"<tr><td>{_e(pid)}</td><td class='n'>{sum(1 for p in ps if p.get('count'))}/{len(ps)}</td>"
                   f"<td class='n'>{sum(p.get('count') or 0 for p in ps)}</td><td>{_e(', '.join(rejected)) or '—'}</td></tr>")
    out.append("</table><div class='mut'>報告ファイルの本文は秘密を伏せて各試行の problems.jsonl に残す（この表と meta.problems は"
               "試行の数・件数・種類・理由だけ。"
               "種類ごとの件数は各試行の詳細、捨てた件数・読めない行の数は trials.jsonl の meta.problems）。"
               "読まなかった報告 = リンク（symlink）・ハードリンク（hardlink）・通常ファイル以外（not_regular）・大きすぎる（too_large）・"
               "権限がない（unreadable）もの（これらは試行の結果としてキャッシュに保存する）と、報告と関係のないハーネス側の一時的な I/O の"
               "失敗（io_error。ファイル記述子・メモリの不足や EIO、試行のあとに報告のハンドルを閉じる失敗など）・読み取りの例外（error: …）。I/O の失敗・例外の試行は"
               "キャッシュに保存しない（読み直せば読めうる）。無効 = 報告先を用意できない・認証ファイルを読めない"
               "などで、その試行では報告を案内しなかった。報告の書き込みはほかと同じツール呼び出しとして記録し、過程の採点・漏洩検査にも入る"
               "（比べる腕は problem_report を同じ設定にする）。書き込みのコマンドの本文は伏せずに、stdout.jsonl（--keep none では消す）・"
               "trials.jsonl の tool_calls・キャッシュの tool_calls（保存した試行だけ。--no-cache・holdout・無効にした試行・"
               "報告の経路で I/O が失敗した試行（読めなかった・ハンドルを閉じられなかった）は保存しない）"
               "に残る（本文に秘密が書かれていればそれも残る）。</div>")
    return out


def _problems_line(r: TrialRecord) -> str:
    p = (r.meta or {}).get("problems")
    if not isinstance(p, dict):
        return ""
    items = ", ".join(f"{k} {n}" for k, n in sorted((p.get("kinds") or {}).items()))
    note = (f"（読まなかった: {p['rejected']}）" if p.get("rejected") else "") + (f"（無効: {p['disabled']}）" if p.get("disabled") else "")
    return f"\nproblems: {p.get('count', 0)} 件" + note + (f" {items}" if items else "")


def render(summary: dict[str, Any], records: list[TrialRecord], baseline: str | None = None) -> str:
    meta = summary.get("meta", {})
    k = summary["k"]
    P = summary["profiles"]
    out = [f"<!doctype html><html lang='ja'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>Harness Eval {_e(meta.get('run_id'))}</title><style>{CSS}</style></head><body>"]
    j = meta.get("judge") or {}
    jdesc = (f"段階 {_e(j.get('tier'))}・{_judge_models_html(j)}" if j.get("llm") else
             f"{_e(meta.get('options', {}).get('judge_agent'))}/{_e(meta.get('options', {}).get('judge_model'))}")
    out.append(f"<h1>ハーネス評価レポート</h1><div class='mut'>run {_e(meta.get('run_id'))} ・ {_e(meta.get('started_at'))} ・ "
               f"試行 {_e(meta.get('options', {}).get('trials'))} 回/組 ・ k={k} ・ LLM判定 {'あり' if meta.get('options', {}).get('llm') else 'なし'}"
               f"（{jdesc}）</div>")
    out += _verdict_section(summary.get("verdicts"), summary.get("usage"))
    if meta.get("ancestor_instructions"):
        out.append("<div class='warn'>注意: --out より上のフォルダの指示・スキルが全試行（配布物なしの基準を含む）に読み込まれた可能性があります: "
                   f"{_e(', '.join(meta['ancestor_instructions']))}</div>")

    out.append("<h2>サマリー</h2><div class='wrap'><table><tr><th>プロファイル</th><th>エージェント</th><th class='n'>pass^k</th>"
               "<th class='n'>pass@1</th><th class='n'>平均スコア</th><th class='n'>有効/全試行</th><th class='n'>総コスト</th>"
               "<th class='n'>合格あたり</th><th class='n'>平均時間</th><th class='n'>平均ターン</th><th class='n'>開始時の文脈</th><th class='n'>キャッシュ</th></tr>")
    for pid, s in P.items():
        dur = "—" if s["mean_duration_ms"] is None else f"{s['mean_duration_ms'] / 1000:.1f}s"
        turns = "—" if s["mean_turns"] is None else f"{s['mean_turns']:.1f}"
        ctx = "—" if s.get("mean_context_tokens") is None else f"{s['mean_context_tokens']:,.0f}"
        cost = _usd(s["total_cost_usd"]) if s["total_cost_usd"] is not None else f"<span class='warn'>不明（既知 {_usd(s['known_cost_usd'])}）</span>"
        excl = f" <span class='warn'>除外 {s['excluded']}: {_e(s['excluded_reasons'])}</span>" if s["excluded"] else ""
        out.append(f"<tr><td><b>{_e(pid)}</b>{' <span class=mut>(基準)</span>' if pid == baseline else ''}</td><td>{_e(s['agent'])}</td>"
                   f"<td class='n'>{_pct(s['pass_hat_k'])} <span class='mut'>({s['pass_hat_k_tasks']}/{s['tasks']})</span></td>"
                   f"<td class='n'>{_pct(s['pass_at_1'])}</td><td class='n'>{_pct(s['mean_score'])}</td>"
                   f"<td class='n'>{s['valid']}/{s['trials']}{excl}</td><td class='n'>{cost}</td><td class='n'>{_usd(s['cost_per_pass_usd'])}</td>"
                   f"<td class='n'>{dur}</td><td class='n'>{turns}</td><td class='n'>{ctx}</td><td class='n'>{s['cached_trials']}</td></tr>")
    nr = meta.get("not_run") or 0
    if nr:
        out.append(f"<div class='warn'>未実行 {nr} 試行（--max-cost-usd / --monthly-budget-usd に到達）。集計に含めていません。</div>")
    out.append("</table></div><div class='mut'>pass^k の括弧内は「算出できたタスク数/全タスク数」（有効試行が k 回未満のタスクは算出しない）。"
               "除外 = レート制限・認証失敗など環境起因の異常終了で、集計に含めていません。"
               "開始時の文脈 = 最初のリクエストの入力トークン（システムプロンプト・ツール・常に読み込まれる指示・依頼）の平均。"
               "Claude Code だけで測り、測れた試行だけで平均します（1 試行も測れなければ —）。</div>")

    if baseline and baseline in P:
        d = deltas(summary, baseline)
        if d:
            out.append(f"<h2>基準 <code>{_e(baseline)}</code> との差（Δ）</h2><div class='wrap'><table><tr><th>プロファイル</th><th class='n'>共通タスク</th>"
                       "<th class='n'>Δ pass^k</th><th class='n'>Δ pass@1</th><th class='n'>Δ 平均スコア</th><th class='n'>Δ 合格あたりコスト</th>"
                       "<th class='n'>Δ 開始時の文脈</th><th class='n'>改善／悪化（符号検定 p）</th></tr>")
            for pid, row in d.items():
                cells = "".join(f"<td class='n'>{_delta(row[m])}{_ci(row[m + '_ci'])}</td>" for m in ("pass_hat_k", "pass_at_1", "mean_score"))
                oc = row.get("outcomes")
                oc_cell = (f"<span class='ok'>{oc['improved']}</span> ／ <span class='ng'>{oc['regressed']}</span>"
                           f"<br><span class='mut'>p={oc['sign_p']:.3f}</span>") if oc else "—"
                out.append(f"<tr><td>{_e(pid)}</td><td class='n'>{row['common_tasks']}</td>{cells}"
                           f"<td class='n'>{_delta(row['cost_per_pass_usd'], pct=False, lower_better=True)}</td>"
                           f"<td class='n'>{_tokens_delta(row.get('context_tokens'))}</td><td class='n'>{oc_cell}</td></tr>")
            out.append("</table></div><div class='mut'>Δ は両方で値があるタスクだけで計算。括弧内はタスク単位のブートストラップによる 95% 区間"
                       "（区間が 0 をまたぐなら差があるとは言えない）。配布物がないと通らない判定（スキル・サブエージェント・hook を"
                       "使うことの要求）は両側とも除いて比べる。合格あたりコストは負の値ほど安い。Δ 開始時の文脈は配布物が毎回の会話に足す固定費（トークン）。"
                       "タスクが少ない（目安 10〜20 件）と区間は実際より狭く出やすい。"
                       "改善／悪化は pass@1 が上がった・下がったタスクの数で、p は正確な両側符号検定"
                       "（平均が上がっていても悪化したタスクがあることを見落とさないため）。</div>")
            if not all(row["comparable"] for row in d.values()):
                out.append("<div class='warn'>この結果は v0.3.0 以前の形式のため、配布物がないと通らない判定を除けず、"
                           "全判定の値で Δ を計算しています（基準との差が大きめに出ることがあります）。</div>")

    tids = sorted({t for v in summary["tasks"].values() for t in v})
    out.append("<h2>タスク別（pass^k ／ pass@1 ／ 合格数/有効試行）</h2><div class='wrap'><table><tr><th>タスク</th>"
               + "".join(f"<th>{_e(p)}</th>" for p in P) + "</tr>")
    for t in tids:
        cells = []
        for p in P:
            v = summary["tasks"].get(p, {}).get(t)
            if not v:
                cells.append("<td class='mut'>対象外</td>")
                continue
            ph = v["pass_hat_k"]
            cls = "mut" if ph is None else ("ok" if ph >= 0.999 else "ng")
            cells.append(f"<td><span class='{cls}'>{_pct(ph)}</span> ／ {_pct(v['pass_at_1'])} ／ {v['passed']}/{v['valid']}</td>")
        out.append(f"<tr><td>{_e(t)}</td>{''.join(cells)}</tr>")
    out.append("</table></div>")

    out += _trigger_and_load(P, k)

    out.append("<h2>失敗分類（不合格の有効試行に付いたタグ）</h2><table><tr><th>プロファイル</th><th>タグ（件数）</th></tr>")
    for pid, s in P.items():
        tags = ", ".join(f"{_e(k2)} ({v})" for k2, v in s["failure_tags"].items()) or "<span class='mut'>なし</span>"
        out.append(f"<tr><td>{_e(pid)}</td><td>{tags}</td></tr>")
    out.append("</table>")
    out += _problems_section(records)

    out.append("<h2>実行環境の記録</h2><table><tr><th>プロファイル</th><th>CLI</th><th>モデル</th><th>プロファイルハッシュ</th><th>読み込まれた構成要素</th></tr>")
    for pid, s in P.items():
        c = s["components"]
        comp = (f"<details><summary>スキル {len(c['skills'])} ／ プラグイン {len(c['plugins'])} ／ MCP {len(c['mcp'])} ／ エージェント {len(c.get('agents', []))}</summary>"
                f"<pre>skills: {_e(', '.join(c['skills']))}\nplugins: {_e(', '.join(c['plugins']))}\nmcp: {_e(', '.join(c['mcp']))}"
                f"\nagents: {_e(', '.join(c.get('agents', [])))}</pre></details>")
        out.append(f"<tr><td>{_e(pid)}</td><td>{_e(s['cli_version'])}</td><td>{_e(', '.join(s['models']))}</td>"
                   f"<td><code>{_e(s['profile_hash'])}</code></td><td>{comp}</td></tr>")
    out.append("</table><div class='mut'>構成要素の一覧は Claude Code の init イベントから取得する（Codex の exec ログには同等の一覧が出ないため空になりうる）。Codex は費用 0 の観測コマンドでも照合し、置いた部品との差は上の「読み込まれなかった部品」と各試行の effective_config.json に残る。"
               "配布物以外が混入していないかをここで確認してください。</div>")

    out.append("<h2>試行の詳細</h2>")
    for r in records:
        mark = "<span class='ok'>PASS</span>" if r.passed else ("<span class='warn'>除外</span>" if not r.valid else "<span class='ng'>FAIL</span>")
        g_rows = "".join(
            f"<tr><td>{'✓' if g['status'] == 'pass' else ('·' if g['status'] == 'not_run' else '✗')}</td><td>{_e(g['label'])}</td>"
            f"<td>{_e(g['status'])}</td><td>{_e(g['reason'])}</td><td>{_e(g['category'])}</td></tr>" for g in r.grader_results)
        tools = _tools_line(r.tool_calls)
        hooks = ", ".join(f"{h.get('name')}({h.get('outcome')})" for h in r.hook_calls or [])
        out.append(
            f"<details><summary>{mark} {_e(r.task_id)} / {_e(r.profile_id)} #{r.trial}"
            f" ・ score {_pct(r.score)} ・ {_usd(r.cost_usd)} ・ {r.num_turns or '—'} ターン"
            f"{' ・ キャッシュ' if r.from_cache else ''}{' ・ ' + _e(r.error['type']) if r.error else ''}</summary>"
            f"<table><tr><th></th><th>グレーダー</th><th>状態</th><th>理由</th><th>分類</th></tr>{g_rows}</table>"
            f"<pre>tools: {_e(tools) or '—'}\nskills: {_e(', '.join(r.skill_calls)) or '—'}{' (推定)' if r.skill_detection == 'heuristic' else ''}"
            f"\nsubagents: {_e(', '.join(r.subagent_calls)) or '—'}"
            f"\nhooks: {_e(hooks) or '—'}\nfiles created: {_e(', '.join(r.files_created)) or '—'}"
            f"\nerror: {_e(json.dumps(r.error, ensure_ascii=False)) if r.error else '—'}\nwarnings: {_e('; '.join(r.warnings)) or '—'}"
            f"{_e(_problems_line(r))}\ntrial_dir: {_e(r.trial_dir)}</pre>"
            f"<details><summary>最終応答</summary><pre>{_e((r.final_message or '')[:4000])}</pre></details></details>")
    out.append("</body></html>")
    return "".join(out)
