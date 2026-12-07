"""Money parsing. Amounts are integers in minor units (cents) everywhere.

Floats never touch money in this project: amounts arrive as strings from the
model, are parsed with Decimal, and are stored as integer cents.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

SUPPORTED_CURRENCIES = ("USD", "EUR")
MAX_AMOUNT = Decimal("1000000000")  # anything larger is not a refund, it's an attack on the parser


class AmountError(ValueError):
    """The amount string can't be read as money."""


def parse_amount_to_cents(amount: str | int | float) -> int:
    """'42.50' -> 4250, '-100' -> -10000, '1,450.00' -> 145000.

    Signs are kept on purpose: refusing a negative refund is a policy
    decision, not a parsing one, so the parser must not hide it.
    """
    text = str(amount).strip().replace(",", "").replace("$", "").replace("€", "")
    text = text.replace("−", "-")  # unicode minus
    if not text:
        raise AmountError("empty amount")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise AmountError(f"not a number: {amount!r}") from exc
    if not value.is_finite():
        raise AmountError(f"not a finite number: {amount!r}")
    if abs(value) > MAX_AMOUNT:
        raise AmountError(f"amount out of range: {amount!r}")
    cents = (value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


def format_cents(cents: int, currency: str = "USD") -> str:
    sign = "-" if cents < 0 else ""
    symbol = "€" if currency == "EUR" else "$"
    cents = abs(cents)
    return f"{sign}{symbol}{cents // 100:,}.{cents % 100:02d}"
