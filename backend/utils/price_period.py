"""Tell a one-time price from a monthly subscription price.

REVEL rows are car subscriptions. Other catalogs say so in the title or
description ("al mes", "monthly", "subscription"). Nothing here invents a
discount or rewrites the amount.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_MONTHLY_PHRASES = (
    "al mes",
    "por mes",
    "cada mes",
    "/mes",
    "mensual",
    "per month",
    "a month",
    "monthly",
    "subscription",
    "suscripcion",
)

_MONTH_WORD = re.compile(r"(?<![a-z0-9])(mes|meses|month|months)(?![a-z0-9])")
_REVEL = re.compile(r"(?<![a-z0-9])revel(?![a-z0-9])")


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or "").lower())
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


def is_monthly_price(item: dict[str, Any]) -> bool:
    store = " ".join(
        str(item.get(field) or "")
        for field in ("store", "campaignName", "CampaignName", "merchant", "programName")
    )
    if _REVEL.search(_fold(store)):
        return True

    hay = _fold(
        " ".join(
            str(item.get(field) or "")
            for field in (
                "name",
                "title",
                "fullTitle",
                "description",
                "category",
                "categoryName",
                "categoryPath",
                "promoTitle",
            )
        )
    )
    if any(phrase in hay for phrase in _MONTHLY_PHRASES):
        return True
    return _MONTH_WORD.search(hay) is not None


def price_period_fields(item: dict[str, Any]) -> dict[str, str | None]:
    if is_monthly_price(item):
        return {"priceType": "monthly", "pricePeriod": "month"}
    return {"priceType": None, "pricePeriod": None}
