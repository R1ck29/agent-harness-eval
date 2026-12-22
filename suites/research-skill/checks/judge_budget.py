"""判定の予算（陸さんの決定 2: 全段階・再調整・再利用の失敗を含む総額上限を先に固定する）。モデルは呼ばない。

- 事前登録: suites/research-skill/judge_budget.json に、段階ごとの上限と総額上限（total_cap_usd）を書く。値は plan() が
  仮定（最大入力長・出力トークン・票数・件数）から計算したものと一致しなければならない（テストで固定）。総額は購読料金ではなく、
  AHE の価格表（harness_eval/prices.json）で換算したガード用の額。
- 承認: approved_by が空のあいだは、偽判定役（試験モード）以外の判定を始めない（金額は陸さんが決める）。
- 台帳: 判定 1 回ごとに見積もり額を台帳（JSONL。実行のたびに同じファイルを指定する）に追記し、段階と総額の残りから
  次の呼び出しを許すか決める（S5: 未処理の判定が残り、次の呼び出しが上限を超えるときだけ止める）。
  CLI の平文出力からは実測トークンを取れないので、各呼び出しは上限寄りの見積もりで数える（S3 の実測による見積もり直しは
  未実装。取得経路がないため、見積もりを実額の上限として扱う）。失敗した呼び出しも数える（再試行の費用も総額に入る）。
- 免除（COD-6 P1・P2）: 予算の承認を免除できるのは、このプロセスの偽判定役の工場（fake_judge）が作り register_fake で登録した
  判定役だけ（関数の属性 fake=True は自己申告なので信じない）。Ledger.authorize は、試験モードの台帳で実判定役（偽でない
  判定役）を呼ぶことを拒み、試験モードかどうかを登録済みの偽判定役から決める。ブラインド比較（blind_pair_judge）と意味判定
  （claim_judge）の両方が同じ台帳と authorize を通る。
"""
from __future__ import annotations

import json
import sys
import uuid
import weakref
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from harness_eval.costs import JUDGE_ASSUMED_OVERHEAD_TOKENS, token_cost  # noqa: E402

BUDGET_FILE = HERE.parent / "judge_budget.json"
# 見積もりの仮定（AHE の judge_call_estimate より出力を多めに取る: 構造化出力で全行を答えるため。Opus v2 §2 (5) の仮定）
ASSUMED: dict[str, Any] = {
    "overhead_tokens": JUDGE_ASSUMED_OVERHEAD_TOKENS,  # CLI が足す固定の指示（12,000）
    "instruction_tokens": 1500,  # claim_judge の手順
    "answer_table_tokens": 2500,  # 正解事実表
    "output_tokens": {"claude_code": 600, "codex": 2000},
    "models": {"claude_code": "claude-opus-5-5", "codex": "gpt-6.2-astra"},
    "chars_per_token": 1,
}
MAX_VOTES = 3  # 1 票 + 不一致・UNKNOWN の行があるレポートは追加 2 票（全件 3 票を上限として登録する）
NEG_MAX_CHARS = 2000
# 段階ごとの件数と最大入力長（字）。正課題のレポートは claim_judge が 40,000 字まで判定する（超えたら判定せず未確定）。
# 較正データは読み込みで 12,000 字以下に制限する。負課題の最終応答は 2,000 字を上限に数える
STAGES: dict[str, dict[str, Any]] = {
    "calibration-tuning": {"reports": 40, "max_chars": 12000, "rounds": 3,
                           "note": "調整用 約 40 件 × (初回 + 基準文の修正 2 回)"},
    "calibration-validation": {"reports": 60, "max_chars": 12000, "rounds": 1, "note": "最終検証用（合成）約 60 件"},
    "pilot": {"reports": 8, "max_chars": 40000, "rounds": 1, "note": "パイロット: 正 4 課題 × 2 腕 × 1 試行（最終検証用に入れる）"},
    "rejudge": {"reports": 20, "max_chars": 40000, "rounds": 1, "note": "同じ入力の再判定の変動（CI 外。決定 4）"},
    "stage1": {"reports": 16, "neg": 8, "max_chars": 40000, "rounds": 1, "note": "Stage 1: 正 16・負 8"},
    "stage2a": {"reports": 8, "neg": 4, "max_chars": 40000, "rounds": 1, "note": "Stage 2a の追加分: 正 8・負 4"},
    "reuse-failure": {"reports": 16, "neg": 8, "max_chars": 40000, "rounds": 1,
                      "note": "Stage 1 の判定の再利用に失敗し、Stage 2a で判定し直す場合（Stage 1 と同額）"},
    "blind": {"blind_items": 80, "max_chars": 40000,
              "note": "既存のブラインド比較: (16 + 24) 項目 × 2 系統 = 80 呼び出し（各 2 レポート）"},
}


def call_usd(family: str, report_chars: int, model: str | None = None) -> Decimal:
    """1 系統・1 票の見積もり（USD）。入力 = 固定の指示 + 手順 + 正解事実表 + 本文。"""
    tokens = {"input": ASSUMED["overhead_tokens"] + ASSUMED["instruction_tokens"] + ASSUMED["answer_table_tokens"]
              + report_chars // ASSUMED["chars_per_token"], "cache_read": 0, "cache_write": 0,
              "output": ASSUMED["output_tokens"][family]}
    usd = token_cost(tokens, model or ASSUMED["models"][family], family)
    if usd is None:
        raise ValueError(f"価格表にないモデルです: {model}（{family}）")
    return Decimal(repr(usd))


def blind_call_usd(family: str, report_chars_each: int) -> Decimal:
    """ブラインド・ペア比較 1 回（2 つのレポート）の見積もり。"""
    tokens = {"input": ASSUMED["overhead_tokens"] + 1000 + 2 * report_chars_each, "cache_read": 0, "cache_write": 0,
              "output": ASSUMED["output_tokens"][family]}
    return Decimal(repr(token_cost(tokens, ASSUMED["models"][family], family)))


def price_family(family: str, model: str | None = None) -> str:
    """価格の系統（claude_code / codex）。系統名に claude を含めるか、価格表の claude のモデルを指定したら claude_code。
    それ以外は出力の多い codex（見積もりが大きい側）で数える。"""
    if "claude" in family or (model or "").startswith("claude"):
        return "claude_code"
    return "codex"


# 予算の免除を認める偽判定役（このプロセスの fake_judge が作ったものだけ。属性の自己申告は信じない）
_VERIFIED_FAKES: weakref.WeakSet[Any] = weakref.WeakSet()


def register_fake(fn: Any) -> Any:
    _VERIFIED_FAKES.add(fn)
    return fn


def is_verified_fake(fn: Any) -> bool:
    try:
        return fn in _VERIFIED_FAKES
    except TypeError:  # 弱参照を作れない呼び出し可能オブジェクトは偽判定役ではない
        return False


def _up(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def plan() -> dict[str, Any]:
    """段階ごとの上限（最悪の場合: 全件 3 票・最大入力長）と総額。judge_budget.json の数値はこれと一致する。"""
    fams = list(ASSUMED["models"])
    out: dict[str, Any] = {}
    for name, st in STAGES.items():
        if name == "blind":
            usd = sum(blind_call_usd(f, st["max_chars"]) for f in fams) / len(fams) * st["blind_items"]
            calls = st["blind_items"]
        else:
            pos = sum(call_usd(f, st["max_chars"]) for f in fams) * MAX_VOTES * st["reports"]
            neg = sum(call_usd(f, NEG_MAX_CHARS) for f in fams) * MAX_VOTES * st.get("neg", 0)
            usd = (pos + neg) * st["rounds"]
            calls = len(fams) * MAX_VOTES * (st["reports"] + st.get("neg", 0)) * st["rounds"]
        out[name] = {"cap_usd": str(_up(usd)), "max_calls": calls, "note": st["note"]}
    total = sum(Decimal(v["cap_usd"]) for v in out.values())
    return {"stages": out, "total_cap_usd": str(total), "assumptions": ASSUMED, "max_votes": MAX_VOTES}


def load_budget(path: Path = BUDGET_FILE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class Ledger:
    """判定の台帳。追記のみ。段階・総額の上限は事前登録の値と、CLI の --max-calls / --max-cost-usd の小さい方。"""
    path: Path
    budget: dict[str, Any]
    stage: str
    max_calls: int
    max_cost_usd: Decimal
    test_mode: bool = False
    session: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        if self.stage not in self.budget["stages"]:
            raise ValueError(f"事前登録にない段階です: {self.stage}（{sorted(self.budget['stages'])}）")
        if not self.test_mode and not self.budget.get("approved_by"):
            raise PermissionError("判定の予算（judge_budget.json）が承認されていません（approved_by が空）。"
                                  "総額上限を陸さんが決めるまで、偽判定役の試験モード以外の判定を始めません")

    def authorize(self, judges: dict[str, Any]) -> bool:
        """判定を始めてよいかを確かめ、試験モードか（登録済みの偽判定役を 1 つでも使うか）を返す。
        試験モードの台帳では実判定役（登録済みの偽判定役でないもの）を 1 つも呼ばない（承認の免除を実判定に使わせない）。"""
        real = sorted(f for f, j in judges.items() if not is_verified_fake(j))
        if self.test_mode and real:
            raise PermissionError(f"試験モードの台帳では偽判定役以外の判定役を呼べません: {real}"
                                  "（予算の承認の免除は偽判定役だけ）")
        if real and not self.budget.get("approved_by"):
            raise PermissionError("判定の予算（judge_budget.json）が承認されていません（approved_by が空）")
        return len(real) < len(judges) or not judges

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        return [json.loads(x) for x in self.path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def _spent(self, pred: Any) -> tuple[Decimal, int]:
        es = [e for e in self.entries() if pred(e)]
        return sum((Decimal(e["usd"]) for e in es), Decimal(0)), len(es)

    def caps(self) -> tuple[Decimal, Decimal, int]:
        """(総額の残り, 段階と今回の実行の残り, 呼べる残りの回数)。"""
        total_spent, _ = self._spent(lambda e: True)
        stage_spent, stage_calls = self._spent(lambda e: e["stage"] == self.stage)
        sess_spent, sess_calls = self._spent(lambda e: e.get("session") == self.session)
        st = self.budget["stages"][self.stage]
        total_left = Decimal(self.budget["total_cap_usd"]) - total_spent
        stage_left = min(Decimal(st["cap_usd"]) - stage_spent, self.max_cost_usd - sess_spent)
        calls_left = min(int(st["max_calls"]) - stage_calls, self.max_calls - sess_calls)
        return total_left, stage_left, calls_left

    def allows(self, usd: Decimal) -> str | None:
        """次の呼び出し（見積もり usd）を許すか。許さなければ理由（S5: 次の呼び出しが上限を超えるときだけ止める）。"""
        total_left, stage_left, calls_left = self.caps()
        if calls_left < 1:
            return "呼び出し回数の上限に達しました"
        if usd > stage_left:
            return f"段階・今回の実行の上限を超えます（残り ${stage_left}、次の見積もり ${usd}）"
        if usd > total_left:
            return f"総額上限を超えます（残り ${total_left}、次の見積もり ${usd}）"
        return None

    def preflight(self, worst_usd: Decimal, worst_calls: int) -> str | None:
        """S2: 最悪の場合（全件 3 票）の見積もりが残りの上限を超えるなら始めない。"""
        total_left, stage_left, calls_left = self.caps()
        if worst_calls > calls_left:
            return f"最悪の場合の呼び出し {worst_calls} 回が上限の残り {calls_left} 回を超えます"
        if worst_usd > min(stage_left, total_left):
            return f"最悪の場合の見積もり ${_up(worst_usd)} が上限の残り ${min(stage_left, total_left)} を超えます"
        return None

    def record(self, family: str, item: str, vote: int, usd: Decimal, ok: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"stage": self.stage, "family": family, "item": item, "vote": vote, "usd": str(usd), "ok": ok,
                                 "session": self.session, "test_mode": self.test_mode}, ensure_ascii=False) + "\n")


def main(argv: list[str] | None = None) -> int:
    """予算の計画（judge_budget.json の数値の根拠）を表示する。"""
    print(json.dumps(plan(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
