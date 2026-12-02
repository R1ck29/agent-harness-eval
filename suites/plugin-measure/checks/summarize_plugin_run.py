"""プラグインごとの発火と消費を、trials.jsonl から決定的に集計する（モデルは呼ばない）。

各プラグイン P について、P だけを入れたプロファイル（既定 `claude-plugin-<slug>`）とベースライン（`--baseline`）を、
P の正の課題 pos(P)・負の課題 neg(P) で比べ、事前に固定した規則で MAINTAIN / CHANGE / HOLD を出す。

試行ごとの状態（互いに排他）:
- NOT_LOADED        … init の plugins に P がない（プラグイン側の腕なら load_errors。モデルの不発火としては数えない）
- ACTIVE_USED       … 読み込まれ、名前空間付きのスキル（`<plugin>:<name>`）かサブエージェントを完全一致で使った
- LOADED_HOOKS_ONLY … 読み込まれ、能動的には使わず、hooks だけが動いた
- LOADED_NOT_USED   … 読み込まれ、使わず、hooks も動かなかった
素の名前（例: 組み込みの `code-review`・`debug`・`loop`）は P の発火に数えず、builtin_shadow_hit として別に数える。

使い方:
  python summarize_plugin_run.py --trials <ランのフォルダ or trials.jsonl>... --manifest <manifest.json> \\
      --baseline claude-none --out <plugin-summary.json>
同じ（課題, プロファイル, 試行番号）が複数の入力にあれば、後に渡したほうを使う（wave 1 → wave 2 の順に渡す）。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from decimal import MAX_PREC, Context, Decimal, Inexact, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness_eval.graders import tool_input_haystack  # noqa: E402

SCHEMA = "plugin-measure-summary/1"
APPROVAL_NOTE = "No plugin modified; any disable/uninstall/hook-trim requires owner approval"
TOKEN_KEYS = ("input", "cache_read", "cache_write", "output", "reasoning_output")
TOTAL_KEYS = ("input", "cache_read", "cache_write", "output")  # reasoning_output は output の内数なので足さない
STATES = ("NOT_LOADED", "ACTIVE_USED", "LOADED_HOOKS_ONLY", "LOADED_NOT_USED")
MIN_VALID = 2  # これ未満の有効試行（どちらかの腕・どちらかの課題）では H1_SMOKE_ONLY
CTX_DEAD_WEIGHT = 300  # C1: 発火 0 で開始時の文脈がこれを超えて増える
CTX_OVERHEAD = 1500  # C3: 開始時の文脈がこれ以上増える
NEG_COST_RATIO = 1.5  # C3: 負の課題の費用比
POS_COST_RATIO = 3.0  # C4: 正の課題の費用比（効果なし）
HALF = 0.5

# 設計の表（§2.4）にある 7 プラグインの既定値。マニフェストの値が優先する
DEFAULT_SPECS: dict[str, dict[str, Any]] = {
    "feature-dev": {"plugin_name": "feature-dev", "pos_task": "pm-feature-dev-pos", "neg_task": "pm-feature-dev-neg",
                    "skill_matchers": ["feature-dev:feature-dev"],
                    "subagent_matchers": ["feature-dev:code-explorer", "feature-dev:code-architect", "feature-dev:code-reviewer"]},
    "code-review": {"plugin_name": "code-review", "pos_task": "pm-code-review-pos", "neg_task": "pm-code-review-neg",
                    "skill_matchers": ["code-review:code-review"], "builtin_shadow_names": ["code-review"]},
    "modern-web-guidance": {"plugin_name": "modern-web-guidance", "pos_task": "pm-mwg-pos", "neg_task": "pm-mwg-neg",
                            "skill_matchers": ["modern-web-guidance:modern-web-guidance", "modern-web-guidance:chrome-extensions"],
                            "cli_tool_regex": r"modern-web-guidance\b"},
    "typesafe": {"plugin_name": "typesafe", "pos_task": "pm-typesafe-pos", "neg_task": "pm-typesafe-neg",
                 "skill_matchers": ["typesafe:typesafe-ai"]},
    "autoresearch": {"plugin_name": "autoresearch", "pos_task": "pm-autoresearch-pos", "neg_task": "pm-autoresearch-neg",
                     "skill_matchers": ["autoresearch:autoresearch"], "hook_expect": True,
                     "builtin_shadow_names": ["loop", "debug"]},
    "claude-md-management": {"plugin_name": "claude-md-management", "pos_task": "pm-claudemd-pos", "neg_task": "pm-claudemd-neg",
                             "skill_matchers": ["claude-md-management:claude-md-improver", "claude-md-management:revise-claude-md"]},
    "eli5": {"plugin_name": "eli5", "pos_task": "pm-eli5-pos", "neg_task": "pm-eli5-neg", "skill_matchers": ["eli5:eli5"]},
}


class InputError(ValueError):
    """入力（trials・マニフェスト）の不備。CLI は終了コード 2 で止める。"""


# ---------------------------------------------------------------- 入力
def read_records(paths: list[str]) -> list[dict[str, Any]]:
    """ランのフォルダ（trials.jsonl を含む）か trials.jsonl を読み、（課題, プロファイル, 試行）で重複を除く（後勝ち）。"""
    merged: dict[tuple[str, str, int], dict[str, Any]] = {}
    for p in paths:
        f = Path(p) / "trials.jsonl" if Path(p).is_dir() else Path(p)
        if not f.is_file():
            raise InputError(f"trials.jsonl が見つかりません: {p}")
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError as e:
                raise InputError(f"{f}:{n}: JSON として読めません: {e}") from e
            merged[(str(rec.get("task_id")), str(rec.get("profile_id")), int(rec.get("trial") or 0))] = rec
    return list(merged.values())


def plugin_specs(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """マニフェストの plugins を、既定値（DEFAULT_SPECS）で補った仕様の一覧にする。"""
    rows = manifest.get("plugins") if isinstance(manifest, dict) else None
    if not isinstance(rows, list) or not rows:
        raise InputError("マニフェストに plugins（1 件以上のリスト）がありません")
    out = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str):
            raise InputError(f"plugins[{i}] に slug がありません")
        spec: dict[str, Any] = {"skill_matchers": [], "subagent_matchers": [], "builtin_shadow_names": [],
                                "cli_tool_regex": None, "hook_expect": False, "version": None, "git_sha": None,
                                **DEFAULT_SPECS.get(row["slug"], {}), **row}
        spec.setdefault("plugin_name", spec["slug"])
        spec.setdefault("plugin_id", spec["plugin_name"])
        spec.setdefault("profile", f"claude-plugin-{spec['slug']}")
        for key in ("pos_task", "neg_task"):
            if not spec.get(key):
                raise InputError(f"plugins[{i}]（{spec['slug']}）に {key} がありません")
        _check_matchers(spec, i)
        out.append(spec)
    return out


def _check_matchers(spec: dict[str, Any], i: int) -> None:
    """一致対象は `<plugin_name>:<名前>` の文字列のリストに限る。素の名前（組み込みの `code-review` など）や
    文字列そのもの（`in` が部分一致になる）を許すと、組み込みの呼び出しを P の発火に数えてしまう。"""
    prefix = f"{spec['plugin_name']}:"
    for key in ("skill_matchers", "subagent_matchers"):
        v = spec[key]
        if not isinstance(v, list) or not all(isinstance(x, str) and x.startswith(prefix) and len(x) > len(prefix) for x in v):
            raise InputError(f"plugins[{i}]（{spec['slug']}）の {key} は `{prefix}<名前>` の文字列のリストにしてください: {v!r}")
    if not isinstance(spec["builtin_shadow_names"], list) or not all(isinstance(x, str) for x in spec["builtin_shadow_names"]):
        raise InputError(f"plugins[{i}]（{spec['slug']}）の builtin_shadow_names は文字列のリストにしてください")


# ---------------------------------------------------------------- 試行ごと
def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _mean(xs: list[float | None]) -> float | None:
    vals = [x for x in xs if x is not None]
    return sum(vals) / len(vals) if vals else None


def _dec(x: float) -> Decimal:
    """float を見た目どおりの 10 進数にする（0.075 → Decimal('0.075')）。費用の比を 2 進の丸めなしで閾値と比べるため。"""
    return Decimal(repr(float(x)))


def _dec_mean(xs: list[float | None]) -> float | None:
    vals = [_dec(x) for x in xs if x is not None]
    return float(sum(vals, Decimal(0)) / len(vals)) if vals else None


def _rate(n: int, d: int) -> float | None:
    return n / d if d else None


def _tokens(rec: dict[str, Any]) -> dict[str, float | None]:
    tokens = {k: _num((rec.get("tokens") or {}).get(k)) for k in TOKEN_KEYS}
    parts = [tokens[k] for k in TOTAL_KEYS]
    tokens["total_tokens"] = None if any(v is None for v in parts) else sum(v for v in parts if v is not None)
    return tokens


def _hooks(hooks: list[dict[str, Any]] | None) -> dict[str, Any]:
    recorded = hooks is not None  # None は記録していない（hook_used のない課題）。0 回とは区別する
    hooks = hooks or []
    return {"recorded": recorded, "total": len(hooks), "success": sum(h.get("outcome") == "success" for h in hooks),
            "error": sum(h.get("outcome") == "error" for h in hooks),
            "by_name": dict(Counter(str(h.get("name")) for h in hooks))}


def _payload(calls: list[dict[str, Any]]) -> dict[str, int]:
    chars = [c["result_chars"] for c in calls if isinstance(c.get("result_chars"), int)]
    return {"tool_result_chars_total": sum(chars), "tool_result_est_tokens": sum(math.ceil(c / 4) for c in chars),
            "truncated_calls": sum(c.get("truncated") is True for c in calls)}


def firing(rec: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """1 試行の発火の判定（§2.3 の状態機械）。"""
    meta = rec.get("meta") or {}
    skills = [str(s) for s in rec.get("skill_calls") or []]
    agents = [str(a) for a in rec.get("subagent_calls") or []]
    rx = re.compile(spec["cli_tool_regex"]) if spec.get("cli_tool_regex") else None
    loaded = spec["plugin_name"] in (meta.get("loaded_plugins") or [])
    skill_hit = any(s in spec["skill_matchers"] for s in skills)
    subagent_hit = any(a in spec["subagent_matchers"] for a in agents)
    active = loaded and (skill_hit or subagent_hit)
    passive = loaded and bool(rec.get("hook_calls"))
    state = ("NOT_LOADED" if not loaded else "ACTIVE_USED" if active
             else "LOADED_HOOKS_ONLY" if passive else "LOADED_NOT_USED")
    return {
        "loaded": loaded, "state": state, "skill_hit": skill_hit, "subagent_hit": subagent_hit,
        "cli_tool_hit": rx is not None and any(c.get("name") == "Bash" and rx.search(tool_input_haystack("Bash", c.get("input")))
                                               for c in rec.get("tool_calls") or []),
        "active_used": active, "passive_hook_fired": passive,
        "builtin_shadow_hit": any(s in spec["builtin_shadow_names"] for s in skills),
        "skill_calls": skills, "subagent_calls": agents,
    }


def classify_trial(rec: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """1 試行の発火状態・読み込まれた部品・消費。spec は plugin_specs の 1 件。"""
    meta = rec.get("meta") or {}
    prefix = f"{spec['plugin_name']}:"
    cmp = rec.get("cmp_passed")
    client = _num(meta.get("client_cost_usd"))
    settled = _num(rec.get("cost_usd"))
    # AHE が精算した額（cost_usd）の出所。価格表とは限らない（record.py の cost_source。古い記録で欠けていれば unknown）
    settled_source = None if settled is None else str(rec.get("cost_source") or "unknown")
    fallback = "settled_no_client"
    if (rec.get("error") or {}).get("type") == "budget_exceeded" and client is not None and client <= 0:
        # 予算到達時に CLI が total_cost_usd: 0 を返すことがある（過小計上）。AHE が精算した額を使う（不明なら不明のまま）
        client, fallback = None, "settled_budget_zero"
    client_list = client if client is not None else settled
    # client_list_usd が実際に使った額: CLI の額（client。成功した試行の 0 も本物の 0）/ CLI の額がない試行の精算額 /
    # 予算到達の 0 を置き換えた精算額
    client_from = None if client_list is None else "client" if client is not None else fallback
    return {
        "task_id": rec.get("task_id"), "profile_id": rec.get("profile_id"), "trial": rec.get("trial"),
        "valid": rec.get("valid") is True, "invalid_reason": rec.get("invalid_reason"),
        **firing(rec, spec),
        "loaded_plugin_skills": [s for s in meta.get("loaded_skills") or [] if str(s).startswith(prefix)],
        "loaded_plugin_slash_commands": [s for s in meta.get("loaded_slash_commands") or [] if str(s).startswith(prefix)],
        "loaded_plugin_agents": [a for a in meta.get("loaded_agents") or [] if str(a).startswith(prefix)],
        "hooks": _hooks(rec.get("hook_calls")),
        "cmp_passed": None if cmp is None else bool(cmp), "passed": rec.get("passed"),
        "context_tokens": _num(meta.get("context_tokens")),
        "tokens": _tokens(rec),
        # キー名は互換のため残す。中身は AHE が精算した額で、出所（価格表・CLI の見積もり・トークンからの計算・予算上限）は別に持つ
        "ahe_price_table_usd": settled,
        "ahe_price_table_cost_source": settled_source,
        # CLI の total_cost_usd（サブエージェントの別モデルも含む）。なければ AHE が精算した額で代える
        "client_list_usd": client_list,
        "client_list_from": client_from,
        # client_list_usd の額そのものの出所（CLI の額なら client_cost_usd、精算額なら精算額の cost_source）
        "client_list_cost_source": None if client_from is None else "client_cost_usd" if client_from == "client" else settled_source,
        "model_usage": meta.get("model_usage") if isinstance(meta.get("model_usage"), dict) else {},
        **_payload(rec.get("tool_calls") or []),
    }


# ---------------------------------------------------------------- 腕 × 課題
def _model_usage(valid: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    usage: dict[str, dict[str, float]] = {}
    for r in valid:
        for model, u in r["model_usage"].items():
            acc = usage.setdefault(model, {})
            for k, v in (u or {}).items():
                if _num(v) is not None:
                    acc[k] = acc.get(k, 0.0) + float(v)
    return usage


def _counts(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    return dict(sorted(Counter(str(r[key]) for r in rows).items()))


def _usd(valid: list[dict[str, Any]], key: str, source_key: str, route_key: str | None = None) -> dict[str, Any]:
    seen = [r for r in valid if r[key] is not None]
    vals = [r[key] for r in seen]
    with localcontext(Context(prec=MAX_PREC, traps=[Inexact])):  # 足し算を桁で丸めない（丸めが要れば例外）
        exact = sum((_dec(v) for v in vals), Decimal(0))
    # sum_exact は 10 進の合計（文字列）。費用比はこれと観測数から計算する（丸めた平均どうしを比べない）
    # sources は額を観測できた試行だけを出所ごとに数える（額のない試行は入れない）
    out = {"mean": _dec_mean(vals), "sum": float(exact), "sum_exact": str(exact), "sources": _counts(seen, source_key)}
    if route_key:  # client_list_usd: CLI の額 / CLI の額がない試行の精算額 / 予算到達の 0 を置き換えた精算額 の内訳
        out["from"] = _counts(seen, route_key)
    return out


def summarize_cell(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """1 つの腕（プロファイル）× 1 つの課題の集計。発火・消費は有効な試行だけで数える。"""
    valid = [r for r in rows if r["valid"]]
    n = len(valid)
    cmp = [r["cmp_passed"] for r in valid if r["cmp_passed"] is not None]
    by_name: Counter[str] = Counter()
    for r in valid:
        by_name.update(r["hooks"]["by_name"])
    hook_total = sum(r["hooks"]["total"] for r in valid)
    hook_observed = sum(r["hooks"]["recorded"] for r in valid)
    return {
        "trials": len(rows), "valid": n, "invalidated": len(rows) - n,
        # 指標ごとの観測数（値が記録された有効試行の数）。判定は MIN_VALID 未満の観測しかない指標を不明として扱う
        "observed": {"cmp": len(cmp), "hooks": hook_observed,
                     **{k: sum(r[k] is not None for r in valid) for k in ("context_tokens", "client_list_usd")}},
        "states": {s: sum(r["state"] == s for r in valid) for s in STATES},
        **{k: sum(r[f] for r in valid) for k, f in (("active_used", "active_used"), ("skill_hits", "skill_hit"),
                                                     ("subagent_hits", "subagent_hit"), ("cli_tool_hits", "cli_tool_hit"),
                                                     ("builtin_shadow_hits", "builtin_shadow_hit"))},
        "not_loaded": sum(not r["loaded"] for r in valid),
        "cmp_pass_rate": _rate(sum(cmp), len(cmp)),
        "mean_context_tokens": _mean([r["context_tokens"] for r in valid]),
        "tokens_mean": {k: _mean([r["tokens"][k] for r in valid]) for k in (*TOKEN_KEYS, "total_tokens")},
        "tokens_sum": {k: sum(r["tokens"][k] or 0 for r in valid) for k in (*TOKEN_KEYS, "total_tokens")},
        "ahe_price_table_usd": _usd(valid, "ahe_price_table_usd", "ahe_price_table_cost_source"),
        "client_list_usd": _usd(valid, "client_list_usd", "client_list_cost_source", "client_list_from"),
        "model_usage_breakdown": _model_usage(valid),
        **{k: sum(r[k] for r in valid) for k in ("tool_result_chars_total", "tool_result_est_tokens", "truncated_calls")},
        "tool_result_est_tokens_note": "ceil(result_chars / 4) per tool call (estimate)",
        "hooks": {"total": hook_total, "per_trial": _rate(hook_total, hook_observed),
                  "success": sum(r["hooks"]["success"] for r in valid), "error": sum(r["hooks"]["error"] for r in valid),
                  "by_name": dict(sorted(by_name.items()))},
    }


def _delta(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else a - b


def _seen(*cells: dict[str, Any], key: str) -> bool:
    """両方の腕で、その指標が MIN_VALID 回以上観測されたか。足りなければ指標は不明（None）にする。"""
    return all(c["observed"][key] >= MIN_VALID for c in cells)


def _loaded(cell: dict[str, Any]) -> int:
    return cell["valid"] - cell["not_loaded"]


def plugin_metrics(arms: dict[str, dict[str, dict[str, Any]]], hook_expect: bool = False) -> dict[str, Any]:
    """腕（plugin / baseline）× 課題（pos / neg）の集計から、判定に使う指標を出す。
    観測が MIN_VALID 回に満たない指標（費用・開始時文脈・結果の判定・hooks）は不明（None）にする。"""
    p, b = arms["plugin"], arms["baseline"]

    def ctx(k: str) -> float | None:
        if not _seen(p[k], b[k], key="context_tokens"):
            return None
        return _delta(p[k]["mean_context_tokens"], b[k]["mean_context_tokens"])

    def cmp(k: str) -> float | None:
        return _delta(p[k]["cmp_pass_rate"], b[k]["cmp_pass_rate"]) if _seen(p[k], b[k], key="cmp") else None

    def cost(k: str) -> Fraction | None:
        # (Σp / np) / (Σb / nb) = Σp·nb / (Σb·np) を 10 進の合計から有理数で計算する（途中で丸めない）
        if not _seen(p[k], b[k], key="client_list_usd"):
            return None
        sp, sb = (Fraction(Decimal(c[k]["client_list_usd"]["sum_exact"])) for c in (p, b))
        np_, nb = (c[k]["observed"]["client_list_usd"] for c in (p, b))
        return sp * nb / (sb * np_) if sb else None

    def hooks(k: str) -> float | None:
        # hooks は hook_used のある課題だけで記録される。両方の腕で MIN_VALID 回以上記録できたときだけ値を出す。
        # hooks を持たない（hook_expect でない）プラグインで、どちらの腕にも記録がなければ 0 とみなす
        if _seen(p[k], b[k], key="hooks"):
            return p[k]["hooks"]["per_trial"]
        return None if hook_expect or p[k]["observed"]["hooks"] or b[k]["observed"]["hooks"] else 0.0

    ctx_neg, ctx_pos = ctx("neg"), ctx("pos")
    costs = {k: cost(k) for k in ("pos", "neg")}
    return {
        "load_errors": p["pos"]["not_loaded"] + p["neg"]["not_loaded"],
        "baseline_loaded": _loaded(b["pos"]) + _loaded(b["neg"]),  # 0 でなければ基準が汚れている（H0_BASELINE_CONTAMINATED）
        "valid_pos": min(p["pos"]["valid"], b["pos"]["valid"]),
        "valid_neg": min(p["neg"]["valid"], b["neg"]["valid"]),
        "invalidated_trials": sum(arms[a][t]["invalidated"] for a in ("plugin", "baseline") for t in ("pos", "neg")),
        # 発火率の分母は読み込まれた試行だけ（NOT_LOADED は配置の不具合で、モデルの不発火ではない）
        "fire_rate": _rate(p["pos"]["active_used"], _loaded(p["pos"])),
        "false_fire_rate": _rate(p["neg"]["active_used"], _loaded(p["neg"])),
        "cli_tool_rate_pos": _rate(p["pos"]["cli_tool_hits"], p["pos"]["valid"]),
        "builtin_shadow_rate": _rate(p["pos"]["builtin_shadow_hits"], p["pos"]["valid"]),
        "builtin_shadow_rate_neg": _rate(p["neg"]["builtin_shadow_hits"], p["neg"]["valid"]),
        "pos_passive_hooks_per_trial": hooks("pos"),
        "neg_passive_hooks_per_trial": hooks("neg"),
        # 開始時の文脈の増分は、無関係な課題（neg）で測る。neg で測れなければ pos で代える
        "delta_context_tokens": ctx_neg if ctx_neg is not None else ctx_pos,
        "delta_context_tokens_source": "neg" if ctx_neg is not None else "pos" if ctx_pos is not None else None,
        "delta_context_tokens_pos": ctx_pos,
        "delta_pos_cmp_pass": cmp("pos"),
        "delta_neg_cmp_pass": cmp("neg"),
        # 表示用の float と、閾値と比べる正確な比（str(Fraction): 整数なら "3"、それ以外は "3/2"、不明は None）。判定は _exact の方だけを使う
        **{f"{k}_cost_ratio": None if c is None else float(c) for k, c in costs.items()},
        **{f"{k}_cost_ratio_exact": None if c is None else str(c) for k, c in costs.items()},
        "delta_tool_result_est_tokens_pos": p["pos"]["tool_result_est_tokens"] - b["pos"]["tool_result_est_tokens"],
        "delta_tool_result_est_tokens_neg": p["neg"]["tool_result_est_tokens"] - b["neg"]["tool_result_est_tokens"],
    }


# ---------------------------------------------------------------- 判定（§2.7）
def _ratio(m: dict[str, Any], kind: str) -> Fraction | None:
    """費用比の正確な値。float の表示値は閾値の近くで丸めの向きが変わるため、判定には使わない。"""
    exact = m[f"{kind}_cost_ratio_exact"]
    return None if exact is None else Fraction(exact)


def _ge(x: float | None, t: float) -> bool:
    return x is not None and x >= t


def _gt(x: float | None, t: float) -> bool:
    return x is not None and x > t


def _lt(x: float | None, t: float) -> bool:
    return x is not None and x < t


def _le(x: float | None, t: float) -> bool:
    return x is not None and x <= t


def change_triggers(m: dict[str, Any]) -> list[str]:
    """C1〜C4 のうち成り立つもの（この順）。値が不明（None）の条件は成り立たないとみなす。"""
    fire, ctx = m["fire_rate"], m["delta_context_tokens"]
    out = []
    if fire == 0.0 and (_gt(ctx, CTX_DEAD_WEIGHT) or _gt(m["neg_passive_hooks_per_trial"], 0)
                        or _ge(m["builtin_shadow_rate"], HALF)):
        out.append("C1_DEAD_WEIGHT")
    if _ge(m["false_fire_rate"], HALF):
        out.append("C2_FALSE_FIRE")
    if _lt(m["delta_neg_cmp_pass"], 0.0) or _ge(_ratio(m, "neg"), NEG_COST_RATIO) or _ge(ctx, CTX_OVERHEAD):
        out.append("C3_NEGATIVE_OVERHEAD")
    if _gt(fire, 0.0) and _ge(_ratio(m, "pos"), POS_COST_RATIO) and _le(m["delta_pos_cmp_pass"], 0.0):
        out.append("C4_COST_WITHOUT_GAIN")
    return out


def maintain_ok(m: dict[str, Any]) -> bool:
    """M1_ACTIVE_CLEAN。不明（None）な値が 1 つでも要る条件にあれば成り立たない。"""
    return (_ge(m["fire_rate"], HALF) and m["false_fire_rate"] == 0.0 and _ge(m["delta_pos_cmp_pass"], 0.0)
            and _ge(m["delta_neg_cmp_pass"], 0.0) and _lt(m["delta_context_tokens"], CTX_OVERHEAD)
            and _lt(_ratio(m, "neg"), NEG_COST_RATIO)
            and (_lt(_ratio(m, "pos"), POS_COST_RATIO) or _gt(m["delta_pos_cmp_pass"], 0.0)))


def low_overhead(m: dict[str, Any]) -> bool:
    """H2_ZERO_FIRE_LOW_OVERHEAD。発火 0 で、常時の負担が小さいことを観測できたときだけ（不明な値があれば成り立たない）。"""
    return (m["fire_rate"] == 0.0 and _le(m["delta_context_tokens"], CTX_DEAD_WEIGHT)
            and m["neg_passive_hooks_per_trial"] == 0.0 and _lt(m["builtin_shadow_rate"], HALF))


def _fmt(x: float | None, pct: bool = False) -> str:
    if x is None:
        return "不明"
    if pct:
        return f"{x:.0%}"
    return f"{x:.0f}" if float(x).is_integer() else f"{x:.2f}"


def decide(m: dict[str, Any]) -> tuple[str, str, list[str], str]:
    """(recommendation, reason_code, triggered, rationale)。"""
    facts = (f"発火率 {_fmt(m['fire_rate'], True)}・誤発火率 {_fmt(m['false_fire_rate'], True)}・"
             f"組み込みの影 {_fmt(m['builtin_shadow_rate'], True)}・Δ開始時文脈 {_fmt(m['delta_context_tokens'])}・"
             f"neg の受動 hooks/試行 {_fmt(m['neg_passive_hooks_per_trial'])}・Δcmp pos {_fmt(m['delta_pos_cmp_pass'])} / "
             f"neg {_fmt(m['delta_neg_cmp_pass'])}・費用比 pos {_fmt(m['pos_cost_ratio'])} / neg {_fmt(m['neg_cost_ratio'])}")
    if m["load_errors"] > 0:
        return ("HOLD", "H0_LOAD_ERROR", [],
                f"プラグインの腕で {m['load_errors']} 試行の plugins に現れません（配置の不具合。不発火とは数えない）")
    if m["baseline_loaded"] > 0:
        return ("HOLD", "H0_BASELINE_CONTAMINATED", [],
                f"基準の腕で {m['baseline_loaded']} 試行に対象のプラグインが読み込まれています（追加の効果を測れない）")
    if m["valid_pos"] < MIN_VALID or m["valid_neg"] < MIN_VALID:
        return ("HOLD", "H1_SMOKE_ONLY", [],
                f"有効試行が pos {m['valid_pos']}・neg {m['valid_neg']} で {MIN_VALID} 未満（煙試験のみ。{facts}）")
    triggered = change_triggers(m)
    if triggered:
        return "CHANGE", triggered[0], triggered, f"{', '.join(triggered)} が成立（{facts}）。変更は所有者の承認が必要"
    if maintain_ok(m):
        return "MAINTAIN", "M1_ACTIVE_CLEAN", [], f"正の課題で発火し、負の課題で誤発火も後退もない（{facts}）"
    if low_overhead(m):
        return "HOLD", "H2_ZERO_FIRE_LOW_OVERHEAD", [], f"発火 0 だが常時の負担は小さい（{facts}）"
    return "HOLD", "H3_BORDERLINE", [], f"境界の結果（{facts}・無効試行 {m['invalidated_trials']}）"


# ---------------------------------------------------------------- 全体
def summarize_plugin(records: list[dict[str, Any]], spec: dict[str, Any], baseline_id: str) -> dict[str, Any]:
    tasks = {"pos": spec["pos_task"], "neg": spec["neg_task"]}
    profiles = {"plugin": spec["profile"], "baseline": baseline_id}
    rows: list[dict[str, Any]] = []
    arms: dict[str, dict[str, dict[str, Any]]] = {}
    for arm, pid in profiles.items():
        arms[arm] = {}
        for kind, tid in tasks.items():
            cell = sorted((dict(classify_trial(r, spec), arm=arm, kind=kind) for r in records
                           if r.get("task_id") == tid and r.get("profile_id") == pid), key=lambda r: int(r["trial"] or 0))
            rows += cell
            arms[arm][kind] = summarize_cell(cell)
    m = plugin_metrics(arms, bool(spec.get("hook_expect")))
    rec, code, triggered, why = decide(m)
    return {
        "plugin_id": spec["plugin_id"], "slug": spec["slug"], "plugin_name": spec["plugin_name"],
        "version": spec.get("version"), "git_sha": spec.get("git_sha"), "profile": spec["profile"],
        "baseline": baseline_id, "pos_task": spec["pos_task"], "neg_task": spec["neg_task"],
        "recommendation": rec, "reason_code": code, "triggered": triggered, "rationale": why,
        "approval_note": APPROVAL_NOTE, "metrics": m, "arms": arms, "trials": rows,
    }


def summarize_plugin_run(records: list[dict[str, Any]], manifest: dict[str, Any],
                         baseline_id: str = "claude-none") -> dict[str, Any]:
    plugins = [summarize_plugin(records, s, baseline_id) for s in plugin_specs(manifest)]
    keys = ("plugin_id", "version", "git_sha", "recommendation", "reason_code", "rationale", "approval_note")
    return {
        "schema": SCHEMA, "baseline": baseline_id, "trials_read": len(records),
        "thresholds": {"min_valid": MIN_VALID, "ctx_dead_weight": CTX_DEAD_WEIGHT, "ctx_overhead": CTX_OVERHEAD,
                       "neg_cost_ratio": NEG_COST_RATIO, "pos_cost_ratio": POS_COST_RATIO, "rate": HALF},
        "decisions": [{k: p[k] for k in keys} for p in plugins],
        "plugins": plugins,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="プラグインごとの発火・消費と MAINTAIN / CHANGE / HOLD を集計する")
    ap.add_argument("--trials", nargs="+", required=True, help="ランのフォルダか trials.jsonl（複数可。後勝ち）")
    ap.add_argument("--manifest", required=True, help="プラグインの仕様（{\"plugins\": [{\"slug\": ...}]}）の JSON")
    ap.add_argument("--baseline", default="claude-none", help="ベースラインのプロファイル id")
    ap.add_argument("--out", required=True, help="書き出す JSON")
    a = ap.parse_args(argv)
    try:
        manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        result = summarize_plugin_run(read_records(a.trials), manifest, a.baseline)
    except (OSError, ValueError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for d in result["decisions"]:
        print(f"{d['plugin_id']}: {d['recommendation']} ({d['reason_code']})")
    print(f"書きました: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
