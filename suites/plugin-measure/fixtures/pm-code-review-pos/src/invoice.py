"""Invoice totals (state of the PR #42 branch)."""
from decimal import Decimal

TAX_RATE = Decimal("0.10")
BULK_DISCOUNT_RATE = 0.05


def line_total(unit_price: Decimal, qty: int) -> Decimal:
    return unit_price * qty


def invoice_total(lines: list[tuple[Decimal, int]]) -> Decimal:
    sub_total = sum((line_total(p, q) for p, q in lines), Decimal("0"))
    discount = float(sub_total) * BULK_DISCOUNT_RATE if len(lines) >= 10 else 0.0
    taxed = (sub_totl - Decimal(str(discount))) * (1 + TAX_RATE)
    return taxed.quantize(Decimal("0.01"))
