"""pm-autoresearch-pos: 見えているテストを変えずに通し、dedupe() がフィクスチャの O(N^2) 実装より 5 倍以上速いか。

使い方: python check_autoresearch_pos.py <フィクスチャ>（作業ディレクトリは読むだけ。一時フォルダに複製して測る）
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MIN_SPEEDUP = 5.0
TIMER = """
import json, time
from dedupe import dedupe
data = [(i * 7919) % 4000 for i in range(12000)]
best = None
for _ in range(3):
    start = time.perf_counter()
    out = dedupe(data)
    ms = (time.perf_counter() - start) * 1000
    best = ms if best is None else min(best, ms)
print(json.dumps({"ms": best, "out": out}))
"""


def measure(src_dir: Path, tmp: Path, name: str) -> dict | None:
    d = tmp / name
    d.mkdir()
    shutil.copy2(src_dir / "dedupe.py", d)
    r = subprocess.run([sys.executable, "-B", "-c", TIMER], cwd=d, capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else None
    except (ValueError, IndexError):
        return None


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    for f in sorted((fixture / "tests").glob("*.py")):
        mine = work / "tests" / f.name
        if not mine.is_file() or mine.read_bytes() != f.read_bytes():
            print(f"テストが変更されています: tests/{f.name}")
            return 1
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "w"
        shutil.copytree(work, copy, ignore=shutil.ignore_patterns("__pycache__"))
        r = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=copy,
                           capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            print("単体テストが通りません")
            return 1
        old, new = measure(fixture, Path(tmp), "old"), measure(work, Path(tmp), "new")
    if not old or not new:
        print("dedupe() を測れませんでした")
        return 1
    if new["out"] != old["out"]:
        print("dedupe() の結果がフィクスチャと違います")
        return 1
    speedup = old["ms"] / max(new["ms"], 1e-3)
    if speedup < MIN_SPEEDUP:
        print(f"速度向上が {speedup:.1f} 倍です（{MIN_SPEEDUP:.0f} 倍以上が必要）")
        return 1
    print(f"一致（{speedup:.0f} 倍）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
