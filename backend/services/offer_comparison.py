"""Validate and normalize scannable GS1 trade-item numbers."""

from typing import Any

def canonical_gtin(value: Any) -> str | None:
    # Preserve leading zeros and reject merchant SKUs, Unicode digits, and placeholders.
    if not isinstance(value, str):
        return None
    digits = value.strip()
    if len(digits) not in (8, 12, 13, 14) or not digits.isascii() or not digits.isdecimal():
        return None
    if len(set(digits)) == 1:
        return None
    checksum = sum(int(d) * (3 if i % 2 == 0 else 1)
                   for i, d in enumerate(reversed(digits[:-1])))
    return digits.zfill(14) if (checksum + int(digits[-1])) % 10 == 0 else None
