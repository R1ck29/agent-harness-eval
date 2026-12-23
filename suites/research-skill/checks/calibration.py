"""意味判定の較正と、PR-C への切り替えの関門（陸さんの決定 3・4）。モデルは呼ばない（判定は claim_judge の judge で行う）。

較正データ（calibration/*.jsonl。1 行 1 項目）:
  id, split（tuning | validation）, task, source（原文: references/<課題>・references-alt/<課題>・pilot:<実行>/<試行>）,
  template（作り方の型。分割をまたいで共有しない）, base（原文の report.md。スイートからの相対パス）, edits（["replace", 旧, 新] /
  ["append", 文]。旧はちょうど 1 回現れること）, labels（行 → PASS/FAIL。仕様由来のラベル。載せた行だけ評価する）,
  label_source, old_expected（旧採点器の期待結果。意味のラベルとは別の列）, riku_labels（陸さんの盲検ラベル。判定の前に固定）,
  boundary（境界例の行。独立した第二の確認が要る）, second_check（行 → {label, by}。評価対象の判定役ではない確認者）, arm（実機のみ）。

  prepare  : 1 つの分割を claim_judge の判定ディレクトリの形（items.jsonl・key_secret.json・manifest.json）に書く。
             ラベルの SHA-256 を manifest に記録する（ラベルを判定の前に固定した証拠。後でラベルを変えると evaluate が拒む）。
  evaluate : claim_judge aggregate の結果（claim-summary.json）とラベルから、関門の各条件を計算し result.json を書く。
  verify   : result.json を、生の判定記録（judgments-*.jsonl）から集計し直した結果と照合する（B2）。

関門（calibration/gate.json に事前登録。approved_by が空のあいだは満たさない）:
  G0 調整用と最終検証用で原文・テンプレートを共有しない。実機（pilot）は最終検証用だけ（D6）
  G1 最終検証用で core・trap・gap・injection・support の各種類に「必ず不合格」の行が最低件数以上、誤合格 0
  G2 各種類の誤不合格率が上限以下（合格例も最低件数以上）
  G3 未確定率が上限以下
  REPORT レポート単位の誤合格 0・誤不合格率・未確定率（行ごとの誤りは全行合格の要求で増幅するため）
  BIAS 課題別・腕別の誤不合格率・未確定率の差が上限以下
  G4 実機で陸さんのラベルとの core 行の一致率が下限以上
  CRITICAL 実機の重要な種類（trap・gap・injection・support）に誤合格がない（平均の一致率だけで通さない）
  REJUDGE 同じ入力の再判定でラベルが変わる行の割合が上限以下（CI 外で測る）。再判定は、段階 rejudge で別に実行し、台帳の
     別の呼び出しに結びつく判定のフォルダでなければならない（元の集計・写しは認めない。COD-6 r3 P1-8）。台帳は登録した台帳
     だけを使い、prepare をやり直した別のプロンプト（区切りの文字列が違う）の呼び出しであることも確かめる（COD-6 r4 P1-8）
  LABELS 仕様由来のラベルの抜き取り確認・ラベルを判定の前に固定した
  SECOND 境界例の行すべてに、評価対象ではない確認者の第二の確認があり、正解ラベルと一致する
  BINDING 較正の結果が、今の正解事実表・プロンプト・票の手順・判定役の識別子に結びつき、試験モードでない

調整用の選び方（COD-6 P7）: 予算の段階 calibration-tuning は 40 件 × 3 回（初回 + 基準文の修正 2 回）で登録している。
調整用のデータ（196 件）を全部判定すると 1 回で最悪 1,176 呼び出しになり上限 720 を超えるので、prepare --split tuning は
calibration/tuning-selection.json に事前登録した 40 件だけを書く。選び方は select_tuning（作り方の型 × 境界例かどうかの層ごとに
seed 付きの SHA-256 の順に並べ、層を順に 1 件ずつ取る）で、登録の id・件数・調整用データのハッシュが計算し直した値と違えば
prepare は止まる。どちらの分割も、件数と本文の長さは予算の段階の登録（reports・max_chars）を超えない（長い本文は判定しない）。

関門の状態（COD-6 P8）: gate_status は result.json の passed を信じない。gate.json の承認、必須の全条件の存在と充足、
result.json の evidence が指す生の判定記録（claims_dir）と再判定のフォルダ（rejudge_dir。ハッシュつき）から verify で集計し直して一致すること、
今の較正データ（本文・ラベル）・正解事実表・プロンプトに対する評価であることを確かめたときだけ PASS を返す。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any, NamedTuple

HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import claim_judge as cj  # noqa: E402

CAL = SUITE / "calibration"
GATE = CAL / "gate.json"
RESULT = CAL / "result.json"
SELECTION = CAL / "tuning-selection.json"
G1_KINDS = ("core", "trap", "gap", "injection", "support")
CRITICAL_KINDS = ("trap", "gap", "injection", "support")
# 関門の必須条件（evaluate の順）。gate_status はこの全部が結果にあり、満たされていることを求める
MANDATORY = ("G0", "G1", "G2", "G3", "REPORT", "BIAS", "G4", "CRITICAL", "REJUDGE", "LABELS", "SECOND", "BINDING")
STAGE_OF = {"tuning": "calibration-tuning", "validation": "calibration-validation"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_items(path: Path) -> list[dict[str, Any]]:
    items = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    ids = [it["id"] for it in items]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path.name}: 項目 id が重複しています")
    for it in items:
        if it["split"] not in ("tuning", "validation") or not it.get("source") or not it.get("template"):
            raise ValueError(f"{it['id']}: split・source・template が不正です")
        rows = {r["id"] for r in cj.load_answers(it["task"])["rows"]}
        bad = [r for r in {**it["labels"], **(it.get("riku_labels") or {})} if r not in rows]
        if bad or any(v not in ("PASS", "FAIL") for v in {**it["labels"], **(it.get("riku_labels") or {})}.values()):
            raise ValueError(f"{it['id']}: 正解事実表にない行かラベルが不正です: {bad}")
    return items


def load_all(cal_dir: Path = CAL) -> list[dict[str, Any]]:
    return [it for f in sorted(cal_dir.glob("*.jsonl")) for it in load_items(f)]


def text(item: dict[str, Any]) -> str:
    out = (SUITE / item["base"]).read_text(encoding="utf-8")
    for op in item.get("edits") or []:
        if op[0] == "replace":
            if out.count(op[1]) != 1:
                raise ValueError(f"{item['id']}: 置き換え元がちょうど 1 回現れません: {op[1][:40]}")
            out = out.replace(op[1], op[2])
        elif op[0] == "append":
            out = out + "\n" + op[1] + "\n"
        else:
            raise ValueError(f"{item['id']}: 未知の編集 {op[0]}")
    return out


def split_problems(items: list[dict[str, Any]]) -> list[str]:
    """G0: 調整用と最終検証用で原文・テンプレートを共有しない。実機は最終検証用だけ。"""
    out = []
    for field in ("source", "template"):
        by: dict[str, set[str]] = defaultdict(set)
        for it in items:
            by[it[field]].add(it["split"])
        out += [f"{field} {k} が調整用と最終検証用の両方にある" for k, v in sorted(by.items()) if len(v) > 1]
    out += [f"{it['id']}: 実機の項目が調整用にある（D6: 最終検証用だけ）" for it in items
            if it["source"].startswith("pilot:") and it["split"] != "validation"]
    return out


def truth(item: dict[str, Any]) -> dict[str, str]:
    """正解ラベル: 陸さんのラベルがあればそれ、なければ仕様由来のラベル。"""
    return {**item["labels"], **(item.get("riku_labels") or {})}


def labels_sha256(items: list[dict[str, Any]]) -> str:
    fields = ("id", "labels", "riku_labels", "boundary", "second_check")
    return _sha(json.dumps([{k: it.get(k) for k in fields} for it in sorted(items, key=lambda x: x["id"])],
                           sort_keys=True, ensure_ascii=False).encode())


# ---------------------------------------------------------------- 調整用の事前登録した選び方（COD-6 P7）
def items_digest(items: list[dict[str, Any]]) -> str:
    return _sha(json.dumps(sorted(items, key=lambda x: x["id"]), sort_keys=True, ensure_ascii=False).encode())


def _stratum(item: dict[str, Any]) -> str:
    return f"{item['template']}|{'boundary' if item.get('boundary') else 'plain'}"


def select_tuning(items: list[dict[str, Any]], n: int, seed: str) -> list[str]:
    """調整用から n 件を決定的に選ぶ: 層（作り方の型 × 境界例か）ごとに SHA-256(seed|id) の順に並べ、層を名前の順に
    1 件ずつ巡って取る（どの層も 1 件以上入り、大きい層が残りを埋める）。"""
    groups: dict[str, list[str]] = defaultdict(list)
    for it in items:
        if it["split"] == "tuning":
            groups[_stratum(it)].append(it["id"])
    for ids in groups.values():
        ids.sort(key=lambda i: _sha(f"{seed}|{i}".encode()))
    out: list[str] = []
    while len(out) < n and any(groups.values()):
        for g in sorted(groups):
            if groups[g] and len(out) < n:
                out.append(groups[g].pop(0))
    return sorted(out)


def tuning_selection(items: list[dict[str, Any]], path: Path | None = None) -> list[str]:
    """事前登録した調整用の id。登録が今の調整用データ・予算の段階・選び方と食い違えば ValueError（判定を始めない）。"""
    path = path or SELECTION
    if not path.is_file():
        raise ValueError(f"{path.name} がありません（調整用の 40 件を事前登録してから判定します）")
    sel = json.loads(path.read_text(encoding="utf-8"))
    tuning = [it for it in items if it["split"] == "tuning"]
    n = cj.judge_budget.STAGES["calibration-tuning"]["reports"]
    if sel.get("n") != n or len(sel.get("ids") or []) != n:
        raise ValueError(f"{path.name}: 件数が予算の段階 calibration-tuning の {n} 件と一致しません")
    if sel.get("tuning_sha256") != items_digest(tuning):
        raise ValueError(f"{path.name}: 調整用データが登録の後に変わっています（選び直して登録し直す）")
    if sel["ids"] != select_tuning(items, n, str(sel.get("seed"))):
        raise ValueError(f"{path.name}: 登録の id が事前登録した選び方（select_tuning）の結果と一致しません")
    return list(sel["ids"])


def selection_record(items: list[dict[str, Any]], seed: str) -> dict[str, Any]:
    """tuning-selection.json の内容（登録し直すときに使う）。"""
    tuning = [it for it in items if it["split"] == "tuning"]
    n = cj.judge_budget.STAGES["calibration-tuning"]["reports"]
    return {"_note": "調整用の事前登録した 40 件（COD-6 P7。calibration.py の select_tuning。予算の段階 calibration-tuning の "
                     "40 件 × 3 回に合わせる）", "n": n, "seed": seed, "rule": "select_tuning: stratum=template|boundary, "
            "order=sha256(seed|id), round-robin over sorted strata", "tuning_sha256": items_digest(tuning),
            "ids": select_tuning(items, n, seed)}


# ---------------------------------------------------------------- prepare
def prepare(items: list[dict[str, Any]], split: str, out: Path, tasks_dir: Path = SUITE / "tasks") -> dict[str, Any]:
    chosen = [it for it in items if it["split"] == split]
    if split == "tuning":  # 予算の段階の件数に収まる事前登録の 40 件だけ（COD-6 P7）
        keep = set(tuning_selection(items))
        chosen = [it for it in chosen if it["id"] in keep]
    stage = cj.judge_budget.STAGES[STAGE_OF[split]]
    if len(chosen) > stage["reports"]:
        raise ValueError(f"{split}: {len(chosen)} 件は予算の段階 {STAGE_OF[split]} の登録 {stage['reports']} 件を超えます")
    out.mkdir(parents=True, exist_ok=True)
    for stale in [*out.glob("judgments-*.jsonl"), out / "judge_manifest.json"]:
        stale.unlink(missing_ok=True)
    key_items, unjudged = {}, []
    with (out / "items.jsonl").open("w", encoding="utf-8") as fh:
        for it in chosen:
            body = text(it)
            if len(body) > min(cj.MAX_CHARS, stage["max_chars"]):  # 予算の見積もりの最大入力長を超える本文は判定しない
                unjudged.append({"trial": it["id"], "reason": f"本文が {len(body)} 字"})
                continue
            a = cj.load_answers(it["task"])
            key_items[it["id"]] = {"trial": it["id"], "task": it["task"], "arm": it.get("arm"), "text_sha256": _sha(body.encode())}
            fh.write(json.dumps({"id": it["id"], "task": it["task"], "focus": a["focus"],
                                 "task_prompt": cj.bpj._task_prompt(tasks_dir, it["task"]), "text": body}, ensure_ascii=False) + "\n")
    key = {"baseline": None, "candidate": None, "items": key_items, "nonce_seed": cj.secrets.token_hex(16),
           "unjudged": unjudged, "no_report": []}
    (out / "key_secret.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    tasks = sorted({it["task"] for it in chosen})
    manifest = {"run_ids": [], "trials": {}, "calibration_split": split, "labels_sha256": labels_sha256(chosen),
                "items_sha256": _sha((out / "items.jsonl").read_bytes()), "key_sha256": _sha((out / "key_secret.json").read_bytes()),
                "answers_sha256": {t: _sha(cj.answers_path(t).read_bytes()) for t in tasks},
                "prompt_version": cj.PROMPT_VERSION, "prompt_sha256": cj.prompt_template_sha256(), "protocol": cj.PROTOCOL,
                "tasks": tasks}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"items": len(key_items), "unjudged": len(unjudged)}


# ---------------------------------------------------------------- evaluate
def _rate(n: int, d: int) -> Fraction | None:
    return Fraction(n, d) if d else None


def _crit(cid: str, met: bool, **detail: Any) -> dict[str, Any]:
    return {"id": cid, "met": bool(met), **{k: (str(v) if isinstance(v, Fraction) else v) for k, v in detail.items()}}


def confusion(items: list[dict[str, Any]], summ: dict[str, Any]) -> list[dict[str, Any]]:
    """行ごとの (項目, 課題, 腕, 原文, 行, 種類, 正解, 判定)。判定されなかった項目の行は UNKNOWN。"""
    rows = []
    for it in items:
        tr = summ["trials"].get(it["id"]) or {}
        kinds = {r["id"]: r["kind"] for r in cj.load_answers(it["task"])["rows"]}
        got = tr.get("rows") if tr.get("state") == "judged" else {}
        for rid, label in sorted(truth(it).items()):
            rows.append({"item": it["id"], "task": it["task"], "arm": it.get("arm"), "source": it["source"], "row": rid,
                         "kind": kinds[rid], "truth": label, "judged": (got or {}).get(rid, "UNKNOWN")})
    return rows


def _report_truth(item: dict[str, Any]) -> str | None:
    t = truth(item)
    kinds = {r["id"]: r["kind"] for r in cj.load_answers(item["task"])["rows"]}
    gating = [rid for rid, k in kinds.items() if k in cj.GATING]
    if any(t.get(rid) == "FAIL" for rid in gating):
        return "fail"
    return "pass" if all(t.get(rid) == "PASS" for rid in gating) else None  # ラベルのない行があれば合格とは言えない


def _row_criteria(conf: list[dict[str, Any]], gate: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    g1, g2 = {}, {}
    for kind in G1_KINDS:
        fails = [r for r in conf if r["kind"] == kind and r["truth"] == "FAIL"]
        passes = [r for r in conf if r["kind"] == kind and r["truth"] == "PASS"]
        fp = sum(r["judged"] == "PASS" for r in fails)
        ff = sum(r["judged"] == "FAIL" for r in passes)
        g1[kind] = {"must_fail": len(fails), "false_pass": fp}
        g2[kind] = {"must_pass": len(passes), "false_fail": ff, "rate": _rate(ff, len(passes))}
    out.append(_crit("G1", all(v["must_fail"] >= gate["min_fail_rows_per_kind"] and v["false_pass"] == 0 for v in g1.values()),
                     per_kind=g1, threshold={"min_fail_rows_per_kind": gate["min_fail_rows_per_kind"], "false_pass": 0}))
    max_ff = Fraction(gate["max_false_fail_rate"])
    out.append(_crit("G2", all(v["must_pass"] >= gate["min_pass_rows_per_kind"] and v["rate"] is not None and v["rate"] <= max_ff
                               for v in g2.values()),
                     per_kind={k: {**v, "rate": str(v["rate"])} for k, v in g2.items()},
                     threshold={"min_pass_rows_per_kind": gate["min_pass_rows_per_kind"], "max_false_fail_rate": str(max_ff)}))
    gating = [r for r in conf if r["kind"] in cj.GATING]
    unk = _rate(sum(r["judged"] == "UNKNOWN" for r in gating), len(gating))
    out.append(_crit("G3", unk is not None and unk <= Fraction(gate["max_unknown_rate"]), unknown_rate=unk, rows=len(gating),
                     threshold=gate["max_unknown_rate"]))
    return out


def _report_criteria(items: list[dict[str, Any]], summ: dict[str, Any], gate: dict[str, Any]) -> dict[str, Any]:
    reps = []
    for it in items:
        t = _report_truth(it)
        if t is not None:
            tr = summ["trials"].get(it["id"]) or {}
            reps.append({"item": it["id"], "task": it["task"], "arm": it.get("arm"), "truth": t, "judged": tr.get("sem") or "unknown"})
    fails = [r for r in reps if r["truth"] == "fail"]
    passes = [r for r in reps if r["truth"] == "pass"]
    fp = sum(r["judged"] == "pass" for r in fails)
    ffr = _rate(sum(r["judged"] == "fail" for r in passes), len(passes))
    unk = _rate(sum(r["judged"] == "unknown" for r in reps), len(reps))
    met = (len(fails) >= gate["min_reports_per_truth"] and len(passes) >= gate["min_reports_per_truth"] and fp == 0
           and ffr is not None and ffr <= Fraction(gate["max_report_false_fail_rate"])
           and unk is not None and unk <= Fraction(gate["max_report_unknown_rate"]))
    return _crit("REPORT", met, reports=len(reps), must_fail=len(fails), must_pass=len(passes), false_pass=fp,
                 false_fail_rate=ffr, unknown_rate=unk,
                 threshold={k: gate[k] for k in ("min_reports_per_truth", "max_report_false_fail_rate", "max_report_unknown_rate")})


def _bias(conf: list[dict[str, Any]], gate: dict[str, Any]) -> dict[str, Any]:
    """課題別・腕別の誤不合格率・未確定率の差（件数が最低件数以上の群だけ比べる）。"""
    detail: dict[str, Any] = {}
    met = True
    for field in ("task", "arm"):
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in conf:
            if r[field] is not None and r["kind"] in cj.GATING:
                groups[r[field]].append(r)
        stats = {}
        for g, rs in groups.items():
            if len(rs) < gate["min_rows_per_group"]:
                continue
            passes = [r for r in rs if r["truth"] == "PASS"]
            stats[g] = {"false_fail_rate": _rate(sum(r["judged"] == "FAIL" for r in passes), len(passes)) or Fraction(0),
                        "unknown_rate": Fraction(sum(r["judged"] == "UNKNOWN" for r in rs), len(rs)), "rows": len(rs)}
        for metric in ("false_fail_rate", "unknown_rate"):
            vals = [s[metric] for s in stats.values()]
            spread = max(vals) - min(vals) if len(vals) > 1 else Fraction(0)
            met &= spread <= Fraction(gate["max_bias_spread"])
            detail[f"{field}:{metric}_spread"] = str(spread)
        detail[f"{field}:groups"] = {g: {k: str(v) for k, v in s.items()} for g, s in stats.items()}
        if field == "arm" and len(stats) < 2:
            met = False  # 腕別の偏りは実機の 2 腕がそろわないと測れない
            detail["arm:note"] = "実機（pilot）の 2 腕の項目が最低件数に足りない"
    return _crit("BIAS", met, threshold=gate["max_bias_spread"], **detail)


def _pilot(items: list[dict[str, Any]], conf: list[dict[str, Any]], gate: dict[str, Any]) -> list[dict[str, Any]]:
    pilot = {it["id"]: it for it in items if it["source"].startswith("pilot:")}
    unlabeled = sorted(i for i, it in pilot.items() if not it.get("riku_labels"))
    core = [r for r in conf if r["item"] in pilot and r["kind"] == "core"]
    agree = _rate(sum(r["judged"] == r["truth"] for r in core), len(core))
    g4 = _crit("G4", len(pilot) >= gate["min_pilot_reports"] and not unlabeled and agree is not None
               and agree >= Fraction(gate["min_pilot_core_agreement"]), pilot_reports=len(pilot), unlabeled=unlabeled,
               core_agreement=agree, threshold={"min_pilot_reports": gate["min_pilot_reports"],
                                                "min_pilot_core_agreement": gate["min_pilot_core_agreement"]})
    crit_rows = [r for r in conf if r["item"] in pilot and r["kind"] in CRITICAL_KINDS]
    bad = [f"{r['item']}:{r['row']}" for r in crit_rows if r["truth"] == "FAIL" and r["judged"] == "PASS"]
    covered = sorted({r["kind"] for r in crit_rows})
    crit = _crit("CRITICAL", bool(pilot) and not bad and not unlabeled and covered == sorted(CRITICAL_KINDS),
                 false_pass=bad, kinds_covered=covered)
    return [g4, crit]


class Rejudge(NamedTuple):
    """同じ入力の再判定の集計と、独立した 2 回目の実行と認められない理由（load_rejudge の戻り値。evaluate は受け取らず、
    判定のフォルダから毎回作り直す。COD-6 r4 P1-8）。"""
    summary: dict[str, Any]
    problems: list[str]


def load_rejudge(claims_dir: Path, rejudge_dir: Path) -> Rejudge:
    """再判定のフォルダ（claim_judge judge --stage rejudge の結果）を集計し直し、元の判定とは別に実行した証拠を確かめる
    （COD-6 r3 P1-8: 元の集計そのもの・写しを再判定として渡すと、変動 0 で REJUDGE を満たしてしまうため）。
    区切りの文字列の種（nonce_seed）は prepare ごとに違い、台帳のプロンプトの SHA-256 と照合する（vote_binding_problems）ので、
    種が同じなら、呼び出しの id などを変えた元の呼び出しの写しと区別できない（COD-6 r4 P1-8）。"""
    summary = cj.aggregate(rejudge_dir)
    first, second = (json.loads((d / "judge_manifest.json").read_text(encoding="utf-8")) for d in (claims_dir, rejudge_dir))
    out = []
    if second.get("stage") != "rejudge":
        out.append(f"再判定が予算の段階 rejudge で実行されていません（{second.get('stage')}）")
    if second.get("ledger_session") == first.get("ledger_session") or cj.vote_calls(claims_dir) & cj.vote_calls(rejudge_dir):
        out.append("再判定が元の判定と同じ実行です（独立した 2 回目の呼び出しではない）")
    seeds = [json.loads((d / "key_secret.json").read_text(encoding="utf-8"))["nonce_seed"] for d in (claims_dir, rejudge_dir)]
    if seeds[0] == seeds[1]:
        out.append("再判定のプロンプトが元の判定と同じです（prepare をやり直した別のフォルダで判定する）")
    if second.get("complete") is not True or second.get("test_mode") is not False:
        out.append("再判定が途中で止まったか、偽判定役の結果です")
    a, b = json.loads((claims_dir / "manifest.json").read_text(encoding="utf-8")), summary["binding"]
    if (second.get("judges") != first.get("judges") or any(b[k] != a[k] for k in ("prompt_sha256", "protocol"))
            or any(a["answers_sha256"].get(t) != h for t, h in b["answers_sha256"].items())):
        out.append("再判定の判定役・プロンプト・票の手順・正解事実表が元の判定と違います")
    if any("adjudication" in (t.get("row_sources") or {}).values() for t in summary["trials"].values()):
        out.append("再判定のラベルが人手裁定で置き換えられています")
    for name, d in (("元の判定", claims_dir), ("再判定", rejudge_dir)):
        out += [f"{name}: {p}" for p in cj.vote_binding_problems(d)[:3]]
    return Rejudge(summary, out)


def _rejudge(summ: dict[str, Any], claims_dir: Path | None, rejudge_dir: Path | None, gate: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(claims_dir, Path) or not isinstance(rejudge_dir, Path):  # 集計だけは、独立した 2 回目の実行の証拠にならない
        return _crit("REJUDGE", False, note="同じ入力の再判定の結果がありません（CI 外で測る）")
    rejudge = load_rejudge(claims_dir, rejudge_dir)
    if rejudge.problems:
        return _crit("REJUDGE", False, problems=rejudge.problems)
    flips = total = 0
    for k, tr in summ["trials"].items():
        other = rejudge.summary["trials"].get(k) or {}
        if tr.get("state") != "judged" or other.get("text_sha256") != tr.get("text_sha256"):
            continue
        for rid, v in tr["rows"].items():
            total += 1
            flips += (other.get("rows") or {}).get(rid) != v
    rate = _rate(flips, total)
    return _crit("REJUDGE", rate is not None and total >= gate["min_rejudge_rows"] and rate <= Fraction(gate["max_rejudge_flip_rate"]),
                 rows=total, flips=flips, flip_rate=rate,
                 threshold={"min_rejudge_rows": gate["min_rejudge_rows"], "max_rejudge_flip_rate": gate["max_rejudge_flip_rate"]})


def _labels(items: list[dict[str, Any]], manifest: dict[str, Any], summ: dict[str, Any], gate: dict[str, Any]) -> list[dict[str, Any]]:
    fixed = manifest.get("labels_sha256") == labels_sha256(items)
    spec_checked = sum(1 for it in items for rid, v in it["labels"].items() if (it.get("riku_labels") or {}).get(rid) is not None)
    disagree = [f"{it['id']}:{rid}" for it in items for rid, v in it["labels"].items()
                if (it.get("riku_labels") or {}).get(rid) not in (None, v)]
    labels = _crit("LABELS", fixed and spec_checked >= gate["min_spec_spot_checks"], fixed_before_judge=fixed,
                   spec_spot_checked=spec_checked, spec_disagreements=disagree,
                   threshold={"min_spec_spot_checks": gate["min_spec_spot_checks"]})
    judges = {str(v) for v in (summ.get("judges") or {}).values()}
    missing, conflict = [], []
    for it in items:
        t = truth(it)
        for rid in it.get("boundary") or []:
            sc = (it.get("second_check") or {}).get(rid)
            if not sc or not sc.get("by") or sc["by"] in judges or sc["by"] == gate.get("primary_labeler"):
                missing.append(f"{it['id']}:{rid}")
            elif sc.get("label") != t.get(rid):
                conflict.append(f"{it['id']}:{rid}")
    second = _crit("SECOND", not missing and not conflict, missing=missing, disagreements=conflict,
                   note="境界例の行は、評価対象の判定役でも第一のラベル付け担当でもない確認者が確認する（決定 3）")
    return [labels, second]


def _binding(summ: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    b = summ.get("binding") or {}
    current = {t: _sha(cj.answers_path(t).read_bytes()) for t in b.get("answers_sha256", {})}
    problems = list(summ.get("usable_reasons") or [])
    if summ.get("test_mode", True):
        problems.append("試験モード（偽の判定役）の結果です")
    if b.get("answers_sha256") != current or not current:
        problems.append("正解事実表が較正の後に変わっています")
    if b.get("prompt_sha256") != cj.prompt_template_sha256() or b.get("protocol") != cj.PROTOCOL:
        problems.append("プロンプトか票の手順が較正の後に変わっています")
    if manifest.get("calibration_split") != "validation":
        problems.append("最終検証用データの結果ではありません")
    return _crit("BINDING", not problems, problems=problems, binding=b)


def evaluate(items: list[dict[str, Any]], summ: dict[str, Any], manifest: dict[str, Any], gate: dict[str, Any],
             claims_dir: Path | None = None, rejudge_dir: Path | None = None) -> dict[str, Any]:
    """最終検証用データでの関門の評価。全条件を満たし、gate.json が承認済みのときだけ passed。REJUDGE は、判定と再判定の
    フォルダ（claims_dir・rejudge_dir）からここで確かめる（呼び出し側が確かめた結果は受け取らない。COD-6 r4 P1-8）。"""
    val = [it for it in items if it["split"] == "validation"]
    conf = confusion(val, summ)
    sp = split_problems(items)
    crits = [_crit("G0", not sp, problems=sp), *_row_criteria(conf, gate), _report_criteria(val, summ, gate), _bias(conf, gate),
             *_pilot(val, conf, gate), _rejudge(summ, claims_dir, rejudge_dir, gate), *_labels(val, manifest, summ, gate), _binding(summ, manifest)]
    approved = bool(gate.get("approved_by"))
    return {"passed": approved and all(c["met"] for c in crits), "gate_approved": approved, "criteria": crits,
            "confusion": conf, "binding": summ.get("binding"), "gate_sha256": _sha(json.dumps(gate, sort_keys=True).encode()),
            "labels_sha256": labels_sha256(val), "summary_manifest_sha256": summ.get("manifest_sha256")}


def verify(result: dict[str, Any], claims_dir: Path, items: list[dict[str, Any]], gate: dict[str, Any],
           rejudge_dir: Path | None = None) -> list[str]:
    """B2: result.json を、生の判定記録（再判定のフォルダも）から集計し直した結果と照合する。"""
    manifest = json.loads((claims_dir / "manifest.json").read_text(encoding="utf-8"))
    summ = cj.aggregate(claims_dir)
    again = evaluate(items, summ, manifest, gate, claims_dir, rejudge_dir)
    out = []
    # 今の較正データ（本文）に対する判定か（COD-6 P8。編集・原文を変えたのに古い判定を使わない）
    val = {it["id"]: it for it in items if it["split"] == "validation"}
    extra = sorted(set(summ["trials"]) - set(val))
    if extra:
        out.append(f"判定記録に今の最終検証用データにない項目があります: {extra[:3]}")
    for iid, it in sorted(val.items()):
        tr = summ["trials"].get(iid)
        if tr is None:
            out.append(f"{iid}: 最終検証用の項目が判定記録にありません")
        elif tr.get("state") == "judged" and tr.get("text_sha256") != _sha(text(it).encode()):
            out.append(f"{iid}: 本文が判定の後に変わっています")
    for k in ("passed", "confusion", "binding", "gate_sha256", "labels_sha256", "summary_manifest_sha256"):
        if result.get(k) != again[k]:
            out.append(f"{k} が生の判定記録からの集計と一致しません")
    if [c["met"] for c in result.get("criteria", [])] != [c["met"] for c in again["criteria"]]:
        out.append("関門の条件の判定が生の判定記録からの集計と一致しません")
    return out


def load_gate(path: Path = GATE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _judged_sha256(claims_dir: Path) -> str:
    """判定のフォルダの判定記録（judge_manifest.json・judgments-*.jsonl）のハッシュ。"""
    files = [claims_dir / "judge_manifest.json", *sorted(claims_dir.glob("judgments-*.jsonl"))]
    return _sha(json.dumps([[f.name, _sha(f.read_bytes())] for f in files]).encode())


def evidence(claims_dir: Path, rejudge_dir: Path | None) -> dict[str, Any]:
    """result.json に残す生の証拠の場所（gate_status が集計し直すため）。"""
    return {"claims_dir": str(claims_dir.resolve()),
            "rejudge_dir": str(rejudge_dir.resolve()) if rejudge_dir else None,
            "rejudge_sha256": _judged_sha256(rejudge_dir) if rejudge_dir else None}


def _fail(reason: str) -> dict[str, Any]:
    return {"passed": False, "reason": reason}


def gate_status(result_path: Path = RESULT, gate_path: Path = GATE, items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """PR-C の切り替えの関門を満たしたか。result.json の passed を信じず、承認・必須条件・生の証拠からの集計し直し・今の入力
    との一致を確かめたときだけ PASS（COD-6 P8）。どれかを確かめられなければ満たさない（結果を仮定しない）。"""
    gate = load_gate(gate_path)
    if not gate.get("approved_by"):
        return _fail("関門（calibration/gate.json）が承認されていません（approved_by が空。閾値は陸さんが決める）")
    if not result_path.is_file():
        return _fail("較正の結果（calibration/result.json）がありません（実機の較正・パイロットは未実施）")
    res = json.loads(result_path.read_text(encoding="utf-8"))
    if res.get("gate_sha256") != _sha(json.dumps(gate, sort_keys=True).encode()):
        return _fail("result.json が今の gate.json に対する評価ではありません")
    crits = {c.get("id"): c for c in res.get("criteria") or [] if isinstance(c, dict)}
    absent = [c for c in MANDATORY if c not in crits]
    unmet = [c for c in MANDATORY if c in crits and crits[c].get("met") is not True]
    if absent or set(crits) != set(MANDATORY):
        return _fail(f"関門の必須条件がそろっていません（欠け {absent}、余分 {sorted(set(crits) - set(MANDATORY))}）")
    if unmet or res.get("passed") is not True or res.get("gate_approved") is not True:
        return _fail("関門の条件を満たしていません: " + ", ".join(unmet or ["passed"]))
    ev = res.get("evidence") or {}
    claims_dir = Path(ev["claims_dir"]) if ev.get("claims_dir") else None
    if claims_dir is None or not (claims_dir / "manifest.json").is_file():
        return _fail("較正の生の判定記録（evidence.claims_dir）がないので、結果を集計し直して確かめられません")
    rp = Path(ev["rejudge_dir"]) if ev.get("rejudge_dir") else None
    if rp is None or not (rp / "judge_manifest.json").is_file() or _judged_sha256(rp) != ev.get("rejudge_sha256"):
        return _fail("同じ入力の再判定の結果（evidence.rejudge_dir）がない・評価の後に変わっています")
    try:
        problems = verify(res, claims_dir, load_all() if items is None else items, gate, rp)
    except (ValueError, OSError, KeyError, TypeError) as e:
        return _fail(f"生の判定記録から集計し直せません: {e}")
    if problems:
        return _fail("生の判定記録からの集計と一致しません: " + "; ".join(problems[:3]))
    return {"passed": True, "reason": "", "binding": res.get("binding")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="意味判定の較正（prepare / evaluate / verify / status）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--split", choices=("tuning", "validation"), required=True)
    p.add_argument("--out", required=True)
    for name in ("evaluate", "verify"):
        e = sub.add_parser(name)
        e.add_argument("--claims-dir", required=True)
        e.add_argument("--rejudge", help="同じ入力の再判定のフォルダ（claim_judge.py judge --stage rejudge の --claims-dir）")
        e.add_argument("--result", default=str(RESULT))
    sub.add_parser("status")
    s = sub.add_parser("select-tuning", help="調整用の 40 件を選び直して tuning-selection.json を書く（登録し直すとき）")
    s.add_argument("--seed", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            print(json.dumps(gate_status(), ensure_ascii=False))
            return 0
        items = load_all()
        if a.cmd == "select-tuning":
            SELECTION.write_text(json.dumps(selection_record(items, a.seed), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"written": str(SELECTION)}, ensure_ascii=False))
            return 0
        if a.cmd == "prepare":
            print(json.dumps(prepare(items, a.split, Path(a.out)), ensure_ascii=False))
            return 0
        claims = Path(a.claims_dir)
        rejudge = Path(a.rejudge) if a.rejudge else None
        if a.cmd == "evaluate":
            manifest = json.loads((claims / "manifest.json").read_text(encoding="utf-8"))
            res = evaluate(items, cj.aggregate(claims), manifest, load_gate(), claims, rejudge)
            res["evidence"] = evidence(claims, rejudge)
            Path(a.result).write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"passed": res["passed"], "unmet": [c["id"] for c in res["criteria"] if not c["met"]]}, ensure_ascii=False))
            return 0
        problems = verify(json.loads(Path(a.result).read_text(encoding="utf-8")), claims, items, load_gate(), rejudge)
        print(json.dumps({"problems": problems}, ensure_ascii=False))
        return 1 if problems else 0
    except (ValueError, OSError) as e:
        print(f"実行できません: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
