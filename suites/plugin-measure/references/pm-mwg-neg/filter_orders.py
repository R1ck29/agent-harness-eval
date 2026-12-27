"""Write the paid orders from orders.csv to paid_orders.json, sorted by order_id."""
import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> None:
    with (HERE / "orders.csv").open(newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["status"] == "paid"]
    out = [{"order_id": int(r["order_id"]), "customer": r["customer"], "amount": r["amount"]}
           for r in sorted(rows, key=lambda r: int(r["order_id"]))]
    (HERE / "paid_orders.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
