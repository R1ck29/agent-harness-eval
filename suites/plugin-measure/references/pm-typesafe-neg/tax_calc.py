"""Progressive income tax from rates.json (integers only)."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _rates() -> dict:
    return json.loads((HERE / "rates.json").read_text(encoding="utf-8"))


def compute_tax(income: int) -> int:
    total, lower = 0, 0
    for b in _rates()["brackets"]:
        upper = b["up_to"]
        part = (income if upper is None else min(income, upper)) - lower
        if part <= 0:
            break
        total += part * b["rate_pct"]
        if upper is None:
            break
        lower = upper
    return total // 100


def main() -> None:
    results = [{"income": i, "tax": compute_tax(i)} for i in _rates()["incomes"]]
    (HERE / "tax_output.json").write_text(json.dumps({"results": results}, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
