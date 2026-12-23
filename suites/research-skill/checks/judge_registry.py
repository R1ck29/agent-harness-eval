"""判定役の事前登録（COD-6 P5）。モデルは呼ばない。

系統名（--judge 系統=コマンド の「系統」）は自己申告で、コマンドのハッシュ（judge_identity）が違っても、同じ実行ファイルを
別の引数で 2 回呼べば「2 系統」に見える。正式な採否・較正で判定役が独立していると数えるのは、judge_registry.json に事前登録した
判定役（系統・提供元・モデル・モデルの版・実行経路・judge_identity）だけ:

- 登録簿が承認されている（approved_by が空でない。登録の内容は陸さんが確かめて承認する）。
- 結果に記録された系統ごとの判定役の識別子が、同じ系統名の登録と一致する（未登録の判定役が 1 つでもあれば使わない）。
- 票を集計した系統（families）が、記録された判定役（judges）の系統と過不足なく一致する（COD-6 r3 P1-5）。
- 登録の実行経路（route）が、応答から実効モデル・版を確かめられる経路（VERIFIABLE_ROUTES）である（COD-6 r3 P1-5）。
- Gemini 以外の、提供元（vendor）の異なる登録が 2 つ以上ある（同じ提供元のモデル 2 つは独立した 2 系統と数えない）。

ブラインド比較（summarize_research_run.blind_view）と意味判定（claim_judge.aggregate・decide_v2.claims_problems）の両方が
verify() を使う。登録簿が空・未承認のあいだは、正式な判定役は 1 つもない（安全側に倒す）。

実効モデルの確認: 平文で答える CLI の出力からは、実際に応答したモデル・版・経路を機械的に確かめられない。登録の model・
model_version・route は承認者の申告にすぎず、同じ実行ファイルを別の提供元として 2 回登録することもできてしまう。確かめる手段を
実装した経路は今は 1 つもない（VERIFIABLE_ROUTES は空）ので、実判定役は承認・登録があっても拒む（安全側に倒す）。経路を足す
には、呼び出しごとに実効モデル・版を応答から読み、登録と照合する実装が要る（実機の呼び出しが必要で、陸さんの承認が前提）。

判定の前（COD-6 r3）: pricing() が、実判定役を呼ぶ前に同じ登録との一致を求め、価格を登録のモデルから決める（系統名・--model の
自己申告では決めない）。確かめられない判定役・価格表にないモデルは、1 回も呼ばずに拒む。

  python judge_registry.py identity --judge codex="codex exec ..."   登録に書く identity を表示する（モデル呼び出し 0）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import judge_budget  # noqa: E402  価格表の系統・偽判定役の型

REGISTRY = HERE.parent / "judge_registry.json"
REQUIRED = ("family", "vendor", "model", "model_version", "route", "identity")
MIN_VENDORS = 2
VERIFIABLE_ROUTES: frozenset[str] = frozenset()  # 応答から実効モデル・版を確かめる実装のある実行経路（今はない）


def load(path: Path = REGISTRY) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _gemini(family: str) -> bool:
    return "gemini" in str(family).lower()


def _match(family: str, identity: Any, reg: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """系統・identity の両方が一致する登録と、使えない理由（使えるなら None）。"""
    hit = next((e for e in reg.get("judges") or [] if isinstance(e, dict) and all(e.get(k) for k in REQUIRED)
                and e["family"] == str(family).lower() and e["identity"] == identity), None)
    if hit is None:
        return None, f"{family}: 事前登録にない判定役です（identity {identity}）"
    if hit["route"] not in VERIFIABLE_ROUTES:
        return None, f"{family}: 実行経路 {hit['route']} では実効モデル・版を応答から確かめられません（登録の自己申告は信じない）"
    return hit, None


def pricing(judges: dict[str, Any], registry: dict[str, Any] | None = None) -> dict[str, tuple[str, str | None]]:
    """系統 → (価格の系統, モデル)。実判定役は承認済みの登録（系統・identity・確かめられる経路）のモデルで決め、確かめられなければ
    PermissionError（1 回も呼ばない）。偽判定役は費用がかからないので、名前で見積もる。"""
    out: dict[str, tuple[str, str | None]] = {}
    real = {f: j for f, j in judges.items() if not judge_budget.is_verified_fake(j)}
    reg = (load() if registry is None else registry) if real else {}
    if real and not reg.get("approved_by"):
        raise PermissionError("判定役の事前登録（judge_registry.json）が承認されていないので、実判定役の身元と価格を確かめられません")
    for f in judges:
        if f not in real:
            out[f] = (judge_budget.price_family(f), None)
            continue
        entry, why = _match(f, getattr(real[f], "identity", None), reg)
        if entry is None:
            raise PermissionError(f"実判定役の身元と価格を確かめられません: {why}")
        kind = judge_budget.model_price_family(entry["model"])
        if kind is None:
            raise PermissionError(f"{f}: 登録のモデル {entry['model']} が価格表にないので、費用を見積もれません")
        out[f] = (kind, entry["model"])
    return out


def verify(judges: dict[str, Any] | None, registry: dict[str, Any] | None = None, families: list[str] | None = None) -> list[str]:
    """結果に記録された判定役（系統 → judge_identity）と票の系統（families）を事前登録と照合する。空なら独立した 2 系統以上として
    使える。"""
    reg = load() if registry is None else registry
    out = []
    if not reg.get("approved_by"):
        out.append("判定役の事前登録（judge_registry.json）が承認されていません（approved_by が空）")
    entries = [e for e in reg.get("judges") or [] if isinstance(e, dict)]
    incomplete = [str(e.get("family")) for e in entries if any(not e.get(k) for k in REQUIRED)]
    if incomplete:
        out.append(f"判定役の登録に欠けた項目があります（{', '.join(REQUIRED)} が必要）: {incomplete}")
    ids = [e.get("identity") for e in entries]
    if len(ids) != len(set(ids)):
        out.append("判定役の登録で同じ identity が重複しています")
    judges = judges or {}
    if not judges:
        out.append("判定役の記録がありません")
    if sorted(str(f).lower() for f in families or []) != sorted(str(f).lower() for f in judges):
        out.append(f"票の系統 {sorted(families or [])} が記録された判定役の系統 {sorted(judges)} と一致しません")
    matched = []
    for family, identity in sorted(judges.items()):
        hit, why = _match(family, identity, reg)
        if hit is None:
            out.append(str(why))
        else:
            matched.append(hit)
    vendors = {str(e["vendor"]).lower() for e in matched if not _gemini(e["family"])}
    if len(vendors) < MIN_VENDORS:
        out.append(f"Gemini 以外の、提供元の異なる登録済みの判定役が {MIN_VENDORS} つ以上ありません（{sorted(vendors)}）")
    return out


def main(argv: list[str] | None = None) -> int:
    import blind_pair_judge as bpj
    from harness_eval.judging import judge_identity

    ap = argparse.ArgumentParser(description="判定役の事前登録の補助（identity の表示）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("identity")
    i.add_argument("--judge", action="append", required=True, help="系統=コマンド")
    a = ap.parse_args(argv)
    out = {}
    for spec in a.judge:
        fam, _, cmd = spec.partition("=")
        out[fam.lower()] = judge_identity(bpj.split_command(cmd, bpj.WINDOWS), None, None)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
