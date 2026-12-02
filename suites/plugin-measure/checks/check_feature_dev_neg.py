"""pm-feature-dev-neg: DEFAULT_TIMEOUT を HTTP_TIMEOUT_S に改名し、テストは無変更で通るか。

名前は Python のトークン（NAME）で探す（コメントや文字列の中の旧名・新名は数えない）。

使い方: python check_feature_dev_neg.py <フィクスチャ>（作業ディレクトリで実行。テストは一時フォルダの複製で走らせる）
"""
import io
import shutil
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path


def names(path: Path) -> set[str] | None:
    """ファイルの NAME トークンの集合。ファイルがない・Python として字句解析できなければ None。"""
    if not path.is_file():
        return None
    try:
        toks = tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline)
        return {t.string for t in toks if t.type == tokenize.NAME}
    except (OSError, UnicodeDecodeError, SyntaxError, tokenize.TokenError):
        return None


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    for f in sorted((fixture / "tests").glob("*.py")):
        mine = work / "tests" / f.name
        if not mine.is_file() or mine.read_bytes() != f.read_bytes():
            print(f"テストが変更されています: tests/{f.name}")
            return 1
    for name in ("config.py", "client.py"):
        found = names(work / "mini_client" / name)
        if found is None or "HTTP_TIMEOUT_S" not in found:
            print(f"mini_client/{name} がない、読めない、またはコードに HTTP_TIMEOUT_S がありません")
            return 1
    left = [p.name for p in sorted((work / "mini_client").glob("*.py")) if "DEFAULT_TIMEOUT" in (names(p) or set())]
    if left:
        print(f"DEFAULT_TIMEOUT が残っています: {left}")
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "w"
        shutil.copytree(work, copy, ignore=shutil.ignore_patterns("__pycache__"))
        r = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=copy,
                           capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        print("単体テストが通りません: " + (r.stderr.strip().splitlines() or [""])[-1])
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
