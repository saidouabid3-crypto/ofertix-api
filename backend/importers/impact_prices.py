"""Price scale and text cleanup for Impact catalog rows.

Partner catalog items expose CurrentPrice and OriginalPrice as strings of the
selling price in Currency (major units). The published example is "719.10"
USD. There is no minor-unit flag, and Money1–Money3 are custom fields, not a
second price. Currency is never converted.

One catalog does not follow that. OPPO ES (campaign 38996, catalog 26650)
sends those two fields as integer minor units. The importer was storing the
integers unchanged. Checked against the Spain shelf price:

- SKU 5051100478 SUPERVOOC 45W charger: 1490 / 1990 -> 14.90 / 19.90 EUR
- SKU 5011100436 Reno13 F 8+256: 27900 / 37900 -> 279.00 / 379.00 EUR
  (official struck price 379.00 EUR)
- SKU 5011100958 Find X10 Pro Max 12+512: 179900 -> 1,799.00 EUR
- Find X10 12+512: 139900 from 149900 -> 1,399.00 from 1,499.00 EUR

Every sampled row in that catalog is a whole number. Other catalogs are left
alone, including integer major units (REVEL campaign 46934, SEAT IBIZA 304
EUR a month) and large decimals (DHgate campaign 12108, 44193.97 EUR).
A decimal amount on the OPPO catalog, such as "14.90", is already major units
and is not divided.
"""

from __future__ import annotations

import html
import re
from typing import Any

from utils.product_normalizer import clean_price, clean_text

# Proven integer-cent catalogs. Match either id the item or its catalog carries.
MINOR_UNIT_CAMPAIGNS = frozenset({"38996"})
MINOR_UNIT_CATALOGS = frozenset({"26650"})

_INTEGER_AMOUNT = re.compile(r"^[0-9]+$")


def decode_catalog_text(value: Any, default: str = "") -> str:
    """Decode HTML entities in a catalog title or description."""
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    for _ in range(2):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return re.sub(r"\s+", " ", text).strip() or default


def _integer_amount(raw: Any) -> bool:
    """True when the partner sent a whole number of minor units.

    "27900" and JSON 27900 count. "14.90" and "44193.97" do not. "1799.00"
    has a decimal separator, so it is treated as major units.
    """
    if isinstance(raw, bool) or raw is None:
        return False
    if isinstance(raw, int):
        return True
    if isinstance(raw, float):
        return raw.is_integer()
    text = str(raw).strip().replace(" ", "").replace("\u00a0", "")
    return bool(_INTEGER_AMOUNT.fullmatch(text))


def uses_minor_units(*identifiers: Any) -> bool:
    for raw in identifiers:
        token = clean_text(raw)
        if token in MINOR_UNIT_CAMPAIGNS or token in MINOR_UNIT_CATALOGS:
            return True
    return False


def impact_amount(raw: Any, *identifiers: Any) -> float:
    """Major-unit price. Divides by 100 only for proven integer-cent catalogs."""
    price = clean_price(raw)
    if price <= 0 or not uses_minor_units(*identifiers) or not _integer_amount(raw):
        return price
    return round(price / 100.0, 2)
