"""判定役の事前登録（COD-6 P5）。モデルは呼ばない。

系統名（--judge 系統=コマンド の「系統」）は自己申告で、コマンドのハッシュ（judge_identity）が違っても、同じ実行ファイルを
別の引数で 2 回呼べば「2 系統」に見える。正式な採否・較正で判定役が独立していると数えるのは、judge_registry.json に事前登録した
判定役（系統・提供元・モデル・モデルの版・実行経路・judge_identity）だけ:

- 登録簿が承認されている（approved_by が空でない。登録の内容は陸さんが確かめて承認する）。
- 結果に記録された系統ごとの判定役の識別子が、同じ系統名の登録と一致する（未登録の判定役が 1 つでもあれば使わない）。
- Gemini 以外の、提供元（vendor）の異なる登録が 2 つ以上ある（同じ提供元のモデル 2 つは独立した 2 系統と数えない）。

ブラインド比較（summarize_research_run.blind_view）と意味判定（claim_judge.aggregate・decide_v2.claims_problems）の両方が
verify() を使う。登録簿が空・未承認のあいだは、正式な判定役は 1 つもない（安全側に倒す）。

実効モデルの確認の限界: 平文で答える CLI の出力からは、実際に応答したモデルを機械的に確かめられない。登録の model・
model_version・route は、承認者がその identity のコマンドで確かめた内容の記録で、実行時には identity（実行ファイルの実体と
内容・引数）の一致だけを照合する。

  python judge_registry.py identity --judge codex="codex exec ..."   登録に書く identity を表示する（モデル呼び出し 0）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REGISTRY = HERE.parent / "judge_registry.json"
REQUIRED = ("family", "vendor", "model", "model_version", "route", "identity")
MIN_VENDORS = 2


def load(path: Path = REGISTRY) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _gemini(family: str) -> bool:
    return "gemini" in str(family).lower()


def verify(judges: dict[str, Any] | None, registry: dict[str, Any] | None = None) -> list[str]:
    """結果に記録された判定役（系統 → judge_identity）を事前登録と照合する。空なら独立した 2 系統以上として使える。"""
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
    matched = []
    for family, identity in sorted(judges.items()):
        hit = next((e for e in entries if e.get("family") == str(family).lower() and e.get("identity") == identity
                    and all(e.get(k) for k in REQUIRED)), None)
        if hit is None:
            out.append(f"{family}: 事前登録にない判定役です（identity {identity}）")
        else:
            matched.append(hit)
    vendors = {str(e["vendor"]).lower() for e in matched if not _gemini(e["family"])}
    if len(vendors) < MIN_VENDORS:
        out.append(f"Gemini 以外の、提供元の異なる登録済みの判定役が {MIN_VENDORS} つ以上ありません（{sorted(vendors)}）")
    return out


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(HERE))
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
