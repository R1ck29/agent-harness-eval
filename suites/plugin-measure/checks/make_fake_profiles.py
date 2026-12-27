"""合成ラン用のフェイクプロファイルとマニフェストを書き出す。

使い方: python make_fake_profiles.py <出力ディレクトリ> [--sandbox off]
- fake-none.yaml（install: []・プラグインなし）と、単一プラグインの fake-plugin-<slug>.yaml（FAKE_SLUGS の 3 件）
- fake-manifest.json（summarize_plugin_run.py に渡す。各プラグインの腕は fake-plugin-<slug>）
どれも agent: claude_code・billing: subscription で、実行ファイルは偽 CLI（fake_plugin_agent.py）。
モデル・ネットワーク・認証情報は使わない。試行は既定で bwrap の中で動く（Linux）。偽 CLI が正解例を読めるよう
sandbox_ro で references を見せる。bwrap のない環境のテストでは --sandbox off を付ける。

プラグインの腕を 3 件にしているのは、設計の合成ランの上限（--max-cost-usd 60）に見積もり
（14 課題の max_budget_usd の合計 $6.30 × 2 試行 × 4 プロファイル = $50.40）を収めるため。
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
# 3 つの結論の型（M1_ACTIVE_CLEAN・C1_DEAD_WEIGHT・C2_FALSE_FIRE）が出るよう選んだプラグイン（fake_plugin_agent.BEHAVIOR）
FAKE_SLUGS = ("eli5", "code-review", "autoresearch")


def write_profile(out_dir: Path, pid: str, description: str, plugin: str, sandbox: str) -> Path:
    refs = str(SUITE / "references")
    lines = [
        f"id: {pid}",
        f"description: {description}",
        "agent: claude_code",
        "billing: subscription  # 偽 CLI（呼び出しごとの請求なし）。--max-cost-usd の事前見積もりには入る",
        f"executable: [{json.dumps(sys.executable)}, {json.dumps(str(HERE / 'fake_plugin_agent.py'))}]",
        "install: []",
        "env:",
        f"  PM_FAKE_REFERENCES: {json.dumps(refs)}",
        f"  PM_FAKE_PLUGIN: {json.dumps(plugin)}",
        f"sandbox_ro: [{json.dumps(refs)}]",
        f"sandbox: {sandbox}",
        "",
    ]
    path = out_dir / f"{pid}.yaml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def manifest() -> dict:
    return {"plugins": [{"slug": s, "plugin_id": f"{s}@synthetic", "plugin_name": s, "version": "0.0.0-synthetic",
                         "git_sha": None, "profile": f"fake-plugin-{s}"} for s in FAKE_SLUGS]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out_dir")
    ap.add_argument("--sandbox", choices=["bwrap", "off"], default="bwrap")
    a = ap.parse_args(argv)
    out_dir = Path(a.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_profile(out_dir, "fake-none", "合成ランのベースライン（プラグインなし）", "", a.sandbox)
    for s in FAKE_SLUGS:
        write_profile(out_dir, f"fake-plugin-{s}", f"合成ランの単一プラグインの腕（{s}）", s, a.sandbox)
    (out_dir / "fake-manifest.json").write_text(json.dumps(manifest(), indent=2) + "\n", encoding="utf-8")
    print(f"フェイクプロファイル {1 + len(FAKE_SLUGS)} 件とマニフェストを {out_dir} に書きました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
