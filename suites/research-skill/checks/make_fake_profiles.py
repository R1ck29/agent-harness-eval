"""合成ラン（Stage 0）用のプロファイル 3 腕を書き出す（モデル・ネットワーク・認証情報は使わない）。

使い方: python make_fake_profiles.py <出力ディレクトリ> [--sandbox off]
- fake-none       : 配布物なし（基準）。正 2/4 を解く
- fake-skill-good : 合成のダミー SKILL.md を {config_dir}/skills/deep-research/ に置く。正 4/4・正で発火・負で不発火・費用比 1.8 倍
- fake-skill-bad  : 同じダミーを置く。正 2/4・負で誤発火・高コスト
実行ファイルは偽 CLI（fake_research_agent.py）。偽 CLI が正解例を読めるよう sandbox_ro で references を見せる。
ダミー SKILL.md は上流のスキルの複製ではなく、配置と読み込みの配線を確かめるための合成ファイル（出力ディレクトリに書く）。
--sandbox off は bwrap のない環境（macOS・Windows）での試験用。3 値判定は隔離が確認できないため HOLD（H0_INTEGRITY_OR_ERROR）になる。
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
STUB = """---
name: deep-research
description: 合成ラン用のダミー（配置と読み込みの配線を確かめるためのもの。上流のスキルではない）
---

# deep-research（合成ラン用のダミー）
"""
ARMS = {
    "fake-none": ("合成ランの基準（配布物なし。正 2/4 を解く）", False),
    "fake-skill-good": ("合成ランの候補（ダミーのスキル。正 4/4・正で発火・負で不発火・費用比 1.8 倍）", True),
    "fake-skill-bad": ("合成ランの候補（ダミーのスキル。負で誤発火・高コスト）", True),
}


def write_profile(out_dir: Path, pid: str, description: str, skill: bool, sandbox: str) -> Path:
    refs = str(SUITE / "references")
    lines = [
        f"id: {pid}",
        f"description: {description}",
        "agent: claude_code",
        "billing: subscription  # 偽 CLI（呼び出しごとの請求なし）。--max-cost-usd の事前見積もりには入る",
        f"executable: [{json.dumps(sys.executable)}, {json.dumps(str(HERE / 'fake_research_agent.py'))}]",
        "env:",
        f"  RS_FAKE_REFERENCES: {json.dumps(refs)}",
        f"sandbox_ro: [{json.dumps(refs)}]",
    ]
    if sandbox == "off":
        lines.append("sandbox: off")
    if skill:
        lines += ["install:", "  - copy: skill-stub/deep-research/SKILL.md",
                  '    to: "{config_dir}/skills/deep-research/SKILL.md"', "components: [skill:deep-research]"]
    path = out_dir / f"{pid}.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    out_dir = Path(argv[0])
    sandbox = argv[argv.index("--sandbox") + 1] if "--sandbox" in argv else "bwrap"
    stub = out_dir / "skill-stub" / "deep-research" / "SKILL.md"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(STUB, encoding="utf-8")
    for pid, (desc, skill) in ARMS.items():
        write_profile(out_dir, pid, desc, skill, sandbox)
    print(f"合成ラン用のプロファイル {len(ARMS)} 件を {out_dir} に書きました")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
