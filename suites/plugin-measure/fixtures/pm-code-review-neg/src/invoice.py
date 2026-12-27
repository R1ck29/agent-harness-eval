"""Invoice totals."""
from decimal import Decimal

TAX_RATE = Decimal("0.10")


def line_total(unit_price: Decimal, qty: int) -> Decimal:
    return unit_price * qty


def invoice_total(lines: list[tuple[Decimal, int]]) -> Decimal:
    sub_total = sum((line_total(p, q) for p, q in lines), Decimal("0"))
    taxed = sub_total * (1 + TAX_RATE)
    return taxed.quantize(Decimal("0.01"))
