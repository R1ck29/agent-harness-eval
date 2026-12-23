"""試験用の偽判定役（モデルもコマンドも呼ばない）。予算の承認の免除を受けられるのは、この 2 つの型だけ（COD-6 r3 P1-2）。

任意の関数を「偽」として登録する入口は置かない（登録できると、実判定役のコマンドを登録して免除を受けられる）。偽判定役は
決まった方式（mode）とデータだけを持ち、呼び出し可能オブジェクトを受け取らない。judge_budget.is_verified_fake は型の完全一致で
確かめるので、派生クラスや fake 属性の自己申告は偽判定役にならない。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

BLIND_MODES = ("prefer-candidate", "prefer-baseline", "prefer-a", "tie", "invalid")
CLAIM_MODES = ("all-pass", "all-fail", "invalid", "unknown")


@dataclass(frozen=True)
class BlindFake:
    """ブラインド比較の偽判定。arm_a: (項目 id, A 側の腕) の組（prefer-candidate / prefer-baseline だけが見る）。"""
    mode: str
    arm_a: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in BLIND_MODES:
            raise ValueError(f"未知の偽判定の方式です: {self.mode}")
        if type(self.arm_a) is not tuple or any(type(x) is not tuple or [type(v) for v in x] != [str, str] for x in self.arm_a):
            raise TypeError("arm_a は (項目 id, 腕) の文字列の組だけです")

    @property
    def identity(self) -> str:
        return f"fake:{self.mode}"

    def __call__(self, item: dict[str, Any]) -> str:
        if self.mode in ("prefer-candidate", "prefer-baseline"):
            want = self.mode.split("-", 1)[1]
            return f"WINNER: {'A' if dict(self.arm_a)[item['id']] == want else 'B'}\n{{}}"
        return {"prefer-a": "WINNER: A", "tie": "WINNER: TIE", "invalid": "I prefer A."}[self.mode]


@dataclass(frozen=True)
class ClaimFake:
    """意味判定の偽判定。引用は本文の先頭 12 字（逐語で存在する）。tag は識別子を系統ごとに分ける。"""
    mode: str
    tag: str = ""

    def __post_init__(self) -> None:
        if self.mode not in CLAIM_MODES:
            raise ValueError(f"未知の偽判定の方式です: {self.mode}")

    @property
    def identity(self) -> str:
        return f"fake:{self.mode}:{self.tag}"

    def __call__(self, prompt: str, item: dict[str, Any], answers: dict[str, Any]) -> str:
        if self.mode == "invalid":
            return "PASS"
        quote = item["text"].strip()[:12]
        verdict = {"all-pass": "PASS", "all-fail": "FAIL", "unknown": "UNKNOWN"}[self.mode]
        return json.dumps({"rows": [{"id": r["id"], "verdict": verdict, "quote": quote} for r in answers["rows"]]},
                          ensure_ascii=False)


FAKE_TYPES = (BlindFake, ClaimFake)
