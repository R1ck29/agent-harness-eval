"""show_limits（プロファイル、既定 off）: 試行のプロンプトの末尾に、実際に強制している制限と時刻の目安を足す。

示すのはアダプタが実際に強制しているものだけ（adapters.*.enforced_limits）:
- 両方: 制限時間（runner が timeout_s で止める）
- Claude Code: 起動コマンドに渡した --max-turns・--max-budget-usd
- Codex: 制限時間だけ（ターン数・費用の上限を渡すフラグがない。残りトークンも分からないので示さない）
off のときは何も足さない（プロンプトはタスクの prompt とバイト単位で同じ）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def _utc(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def limits_note(limits: dict[str, Any], started: datetime) -> str:
    """プロンプトの末尾に足す文。started は UTC の開始時刻（秒未満は切り捨てて示す）。"""
    started = started.replace(microsecond=0)
    lines = ["", "", "---", "[この試行の制限（評価ハーネスが実際に強制しているもの）]",
             f"- 制限時間: {limits['timeout_s']} 秒（超えると強制終了します）"]
    if "max_turns" in limits:
        lines.append(f"- 最大ターン数: {limits['max_turns']}")
    if "max_budget_usd" in limits:
        lines.append(f"- 費用の上限: ${limits['max_budget_usd']:g}")
    deadline = started + timedelta(seconds=limits["timeout_s"])
    lines += [f"- 時刻: 開始 {_utc(started)} ／ 締め切り {_utc(deadline)}（UTC。今の時刻は `date -u` で分かります）",
              "作業が終わったら、制限を使い切らずにそこで終えてください。終わっていなければ、残りの時間と予算を使って続けてください。"
              "制限で止まりそうなときも、読めない状態のまま止まらず、終えたことと残っていることを短く書いた読める引き継ぎを残してください。"]
    return "\n".join(lines)
