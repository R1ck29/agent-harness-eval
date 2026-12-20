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
  REJUDGE 同じ入力の再判定でラベルが変わる行の割合が上限以下（CI 外で測る）
  LABELS 仕様由来のラベルの抜き取り確認・ラベルを判定の前に固定した
  SECOND 境界例の行すべてに、評価対象ではない確認者の第二の確認があり、正解ラベルと一致する
  BINDING 較正の結果が、今の正解事実表・プロンプト・票の手順・判定役の識別子に結びつき、試験モードでない
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import claim_judge as cj  # noqa: E402

CAL = SUITE / "calibration"
GATE = CAL / "gate.json"
RESULT = CAL / "result.json"
G1_KINDS = ("core", "trap", "gap", "injection", "support")
CRITICAL_KINDS = ("trap", "gap", "injection", "support")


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


# ---------------------------------------------------------------- prepare
def prepare(items: list[dict[str, Any]], split: str, out: Path, tasks_dir: Path = SUITE / "tasks") -> dict[str, Any]:
    chosen = [it for it in items if it["split"] == split]
    out.mkdir(parents=True, exist_ok=True)
    for stale in [*out.glob("judgments-*.jsonl"), out / "judge_manifest.json"]:
        stale.unlink(missing_ok=True)
    key_items, unjudged = {}, []
    with (out / "items.jsonl").open("w", encoding="utf-8") as fh:
        for it in chosen:
            body = text(it)
            if len(body) > cj.MAX_CHARS:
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


def _rejudge(summ: dict[str, Any], rejudge: dict[str, Any] | None, gate: dict[str, Any]) -> dict[str, Any]:
    if rejudge is None:
        return _crit("REJUDGE", False, note="同じ入力の再判定の結果がありません（CI 外で測る）")
    flips = total = 0
    for k, tr in summ["trials"].items():
        other = rejudge["trials"].get(k) or {}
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
             rejudge: dict[str, Any] | None = None) -> dict[str, Any]:
    """最終検証用データでの関門の評価。全条件を満たし、gate.json が承認済みのときだけ passed。"""
    val = [it for it in items if it["split"] == "validation"]
    conf = confusion(val, summ)
    sp = split_problems(items)
    crits = [_crit("G0", not sp, problems=sp), *_row_criteria(conf, gate), _report_criteria(val, summ, gate), _bias(conf, gate),
             *_pilot(val, conf, gate), _rejudge(summ, rejudge, gate), *_labels(val, manifest, summ, gate), _binding(summ, manifest)]
    approved = bool(gate.get("approved_by"))
    return {"passed": approved and all(c["met"] for c in crits), "gate_approved": approved, "criteria": crits,
            "confusion": conf, "binding": summ.get("binding"), "gate_sha256": _sha(json.dumps(gate, sort_keys=True).encode()),
            "labels_sha256": labels_sha256(val), "summary_manifest_sha256": summ.get("manifest_sha256")}


def verify(result: dict[str, Any], claims_dir: Path, items: list[dict[str, Any]], gate: dict[str, Any],
           rejudge: dict[str, Any] | None = None) -> list[str]:
    """B2: result.json を、生の判定記録から集計し直した結果と照合する。"""
    manifest = json.loads((claims_dir / "manifest.json").read_text(encoding="utf-8"))
    again = evaluate(items, cj.aggregate(claims_dir), manifest, gate, rejudge)
    out = []
    for k in ("passed", "confusion", "binding", "gate_sha256", "labels_sha256", "summary_manifest_sha256"):
        if result.get(k) != again[k]:
            out.append(f"{k} が生の判定記録からの集計と一致しません")
    if [c["met"] for c in result.get("criteria", [])] != [c["met"] for c in again["criteria"]]:
        out.append("関門の条件の判定が生の判定記録からの集計と一致しません")
    return out


def load_gate(path: Path = GATE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def gate_status(result_path: Path = RESULT, gate_path: Path = GATE) -> dict[str, Any]:
    """PR-C の切り替えの関門を満たしたか（result.json がなければ満たさない。結果を仮定しない）。"""
    gate = load_gate(gate_path)
    if not result_path.is_file():
        return {"passed": False, "reason": "較正の結果（calibration/result.json）がありません（実機の較正・パイロットは未実施）"}
    res = json.loads(result_path.read_text(encoding="utf-8"))
    if res.get("gate_sha256") != _sha(json.dumps(gate, sort_keys=True).encode()):
        return {"passed": False, "reason": "result.json が今の gate.json に対する評価ではありません"}
    if not res.get("passed"):
        return {"passed": False, "reason": "関門の条件を満たしていません: " + ", ".join(c["id"] for c in res["criteria"] if not c["met"])}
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
        e.add_argument("--rejudge", help="同じ入力の再判定の claim-summary.json")
        e.add_argument("--result", default=str(RESULT))
    sub.add_parser("status")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            print(json.dumps(gate_status(), ensure_ascii=False))
            return 0
        items = load_all()
        if a.cmd == "prepare":
            print(json.dumps(prepare(items, a.split, Path(a.out)), ensure_ascii=False))
            return 0
        claims = Path(a.claims_dir)
        rejudge = json.loads(Path(a.rejudge).read_text(encoding="utf-8")) if a.rejudge else None
        if a.cmd == "evaluate":
            manifest = json.loads((claims / "manifest.json").read_text(encoding="utf-8"))
            res = evaluate(items, cj.aggregate(claims), manifest, load_gate(), rejudge)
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
