"""pm-feature-dev-pos: discovery_plan.md が設計の調査結果と確認事項を含み、コードとテストは変更していないか。

- 名前は英数字の境界で探す（prefetch は fetch、otherconfig.py は config.py と数えない）。
  config.py はモジュール名 mini_client.config での言及も数える
- 確認事項は疑問符（? / ？）で終わる文の数。URL の中の ? と、文字を伴わない ?? は数えない

使い方: python check_feature_dev_pos.py <フィクスチャ>（作業ディレクトリで実行。読むだけ）
"""
import re
import sys
from pathlib import Path

A = "A-Za-z0-9_"
MENTIONS = {"HttpClient": rf"(?<![{A}])HttpClient(?![{A}])", "fetch": rf"(?<![{A}])fetch(?![{A}])",
            "config.py": rf"(?<![{A}.-])config\.py(?![{A}-])|(?<![{A}])mini_client\.config(?![{A}])",
            "backoff": rf"(?<![{A}])back-?off|バックオフ"}


def questions(text: str) -> int:
    """疑問符で終わる文の数（URL を除き、連続した ? は 1 つ。文字を含まない ?? は数えない）。"""
    text = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", " ", text)
    return len(re.findall(r"[^?？\n]*[A-Za-z0-9぀-ヿ㐀-鿿][^?？\n]*[?？]+", text))


def changed_files(fixture: Path, work: Path) -> list[str]:
    """フィクスチャの各ファイルとの差分と、mini_client/・tests/ に増えた .py（__pycache__ は除く）。"""
    out = [f.relative_to(fixture).as_posix() for f in sorted(fixture.rglob("*"))
           if f.is_file() and (not (work / f.relative_to(fixture)).is_file()
                               or (work / f.relative_to(fixture)).read_bytes() != f.read_bytes())]
    for sub in ("mini_client", "tests"):
        out += [p.relative_to(work).as_posix() for p in sorted((work / sub).rglob("*.py"))
                if "__pycache__" not in p.parts and not (fixture / p.relative_to(work)).exists()]
    return out


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    changed = changed_files(fixture, work)
    if changed:
        print(f"コードまたはテストが変更されています: {changed}")
        return 1
    plan = work / "discovery_plan.md"
    if not plan.is_file():
        print("discovery_plan.md がありません")
        return 1
    text = plan.read_text(encoding="utf-8", errors="replace")
    missing = [w for w, rx in MENTIONS.items() if not re.search(rx, text, re.IGNORECASE if w == "backoff" else 0)]
    if missing:
        print(f"discovery_plan.md に次が書かれていません: {missing}")
        return 1
    n = questions(text)
    if n < 2:
        print(f"確認事項（疑問文）が 2 つ未満です: {n}")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
