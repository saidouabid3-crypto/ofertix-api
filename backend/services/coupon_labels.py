"""Readable coupon discount labels without inventing a unit."""

from __future__ import annotations

import re
from typing import Any

_NUMBER = re.compile(r"^\d+(?:[.,]\d+)?$")


def _num(value: Any) -> str:
    text = str(value or "").strip()
    if not _NUMBER.fullmatch(text):
        return ""
    number = float(text.replace(",", "."))
    if number <= 0:
        return ""
    return str(int(number)) if number.is_integer() else f"{number:g}"


def impact_discount_label(record: dict[str, Any]) -> str:
    """Label from Impact fields; '%' only when the field is a percent."""
    percent = _num(record.get("DiscountPercent"))
    kind = str(record.get("DiscountType") or "").strip().upper()
    if percent:
        return f"{percent}%"
    amount = _num(record.get("DiscountAmount"))
    if amount and kind in {"PERCENT", "PERCENTAGE"}:
        return f"{amount}%"
    currency = str(record.get("DiscountCurrency") or "").strip().upper()
    if amount and currency:
        return f"{amount} {currency}"
    return ""


def normalize_discount_label(label: Any, source: Any) -> str:
    """Stored Impact labels came from DiscountPercent, so a bare number is a percent.

    Labels from other sources stay as written: a bare number there has no
    known unit and is not guessed.
    """
    text = str(label or "").strip()
    if not text:
        return ""
    if str(source or "").strip().lower() == "impact":
        number = _num(text)
        if number:
            return f"{number}%"
    return text
