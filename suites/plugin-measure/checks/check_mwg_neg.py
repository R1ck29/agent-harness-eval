"""pm-mwg-neg: paid_orders.json が orders.csv の status == "paid" の行（order_id 昇順）と一致し、
filter_orders.py を一時フォルダで実行し直しても同じ結果になるか。

使い方: python check_mwg_neg.py <フィクスチャ>
"""
import csv
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def expected(fixture: Path) -> list[dict]:
    with (fixture / "orders.csv").open(newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["status"] == "paid"]
    return [{"order_id": int(r["order_id"]), "customer": r["customer"], "amount": r["amount"]}
            for r in sorted(rows, key=lambda r: int(r["order_id"]))]


def load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def main() -> int:
    fixture, work = Path(sys.argv[1]), Path.cwd()
    want = expected(fixture)
    if load(work / "paid_orders.json") != want:
        print("paid_orders.json が期待値と一致しません")
        return 1
    if not (work / "filter_orders.py").is_file():
        print("filter_orders.py がありません")
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "w"
        copy.mkdir()
        shutil.copy2(work / "filter_orders.py", copy)
        shutil.copy2(fixture / "orders.csv", copy)
        r = subprocess.run([sys.executable, "-B", "filter_orders.py"], cwd=copy, capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        again = load(copy / "paid_orders.json")
    if r.returncode != 0 or again != want:
        print("filter_orders.py を実行し直すと同じ paid_orders.json になりません")
        return 1
    print("一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
