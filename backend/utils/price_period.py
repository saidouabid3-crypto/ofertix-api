"""Tell a one-time price from a monthly subscription price.

REVEL rows are car subscriptions: the amount is the monthly charge.

Other catalogs are monthly only when the amount itself is a monthly charge.
A warranty length ("quality warranty: 6 months"), a season ("warmer
months", "winter months"), "birthday month", a credit allowance
("2,000 paid credits per month"), or an annual plan ("Billed annually at
$16/month" with the year total stored) is not a monthly price. The words
month, months, mes, and meses are not enough on their own. Nothing here
rewrites the amount, converts currency, or invents a discount.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_REVEL = re.compile(r"(?<![a-z0-9])revel(?![a-z0-9])")

# The stored amount is a year total, even when the copy quotes a monthly rate.
_ANNUAL_BILLING = re.compile(
    r"\((?:annual|anual)\)"
    r"|(?<![a-z0-9])(?:billed|paid|charged|facturado|cobrado)\s+"
    r"(?:annually|yearly|anual(?:mente)?)"
    r"|(?<![a-z0-9])(?:annual|yearly|anual)\s+"
    r"(?:plan|subscription|suscripcion|billing|bill|fee)"
    r"|(?<![a-z0-9])(?:per|a|each)\s+year(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:al|por|cada)\s+ano(?![a-z0-9])"
)

_ANNUAL_NAME = re.compile(
    r"\((?:annual|anual)\)|(?<![a-z0-9])(?:annual|yearly|anual)(?![a-z0-9])"
)

# Duration of a guarantee, not the billing period of the price.
_WARRANTY_DURATION = re.compile(
    r"(?:quality\s+)?warrant(?:y|ies)\s*:?\s*\d+\s*months?"
    r"|\d+\s*months?\s+(?:quality\s+)?warrant(?:y|ies)"
    r"|(?:quality\s+)?garantia\s*:?\s*(?:de\s+)?\d+\s*mes(?:es)?"
    r"|\d+\s*mes(?:es)?\s+(?:de\s+)?garantia"
)

# How many credits the plan includes, not what the charge recurs on.
_CREDIT_ALLOWANCE = re.compile(
    r"\d[\d,\.]*\s*(?:paid\s+)?credits?\s+(?:per|a|/)\s*months?"
    r"|(?:paid\s+)?credits?\s+(?:per|a|/)\s*months?"
    r"|\d[\d,\.]*\s*creditos?\s+(?:al|por|cada)\s+mes(?:es)?"
    r"|creditos?\s+(?:al|por|cada)\s+mes(?:es)?"
)

_MONTHLY_CHARGE = re.compile(
    r"\((?:monthly|mensual)\)"
    r"|(?:/month|/mes)(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:"
    r"al mes|por mes|cada mes|mensual|"
    r"per month|a month|each month|every month|monthly|"
    r"billed monthly|charged monthly|paid monthly|"
    r"subscription|suscripcion"
    r")(?![a-z0-9])"
)


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or "").lower())
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


def _name_text(item: dict[str, Any]) -> str:
    return _fold(
        " ".join(
            str(item.get(field) or "")
            for field in ("name", "title", "fullTitle")
        )
    )


def _offer_text(item: dict[str, Any]) -> str:
    return _fold(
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


def _annual_charge(item: dict[str, Any]) -> bool:
    """True when the stored amount is a year total, not the monthly rate."""
    if _ANNUAL_NAME.search(_name_text(item)):
        return True
    return _ANNUAL_BILLING.search(_offer_text(item)) is not None


def _charge_text(item: dict[str, Any]) -> str:
    text = _offer_text(item)
    text = _WARRANTY_DURATION.sub(" ", text)
    text = _CREDIT_ALLOWANCE.sub(" ", text)
    return text


def is_monthly_price(item: dict[str, Any]) -> bool:
    store = " ".join(
        str(item.get(field) or "")
        for field in ("store", "campaignName", "CampaignName", "merchant", "programName")
    )
    if _REVEL.search(_fold(store)):
        return True
    if _annual_charge(item):
        return False
    return _MONTHLY_CHARGE.search(_charge_text(item)) is not None


def price_period_fields(item: dict[str, Any]) -> dict[str, str | None]:
    if is_monthly_price(item):
        return {"priceType": "monthly", "pricePeriod": "month"}
    return {"priceType": None, "pricePeriod": None}
