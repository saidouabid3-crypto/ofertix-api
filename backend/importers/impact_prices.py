"""Price scale and text cleanup for Impact catalog rows.

Partner catalog items expose CurrentPrice and OriginalPrice as decimal
strings in Currency (major units). The published example is "719.10".
There is no minor-unit flag. Currency is never converted.

OPPO ES (campaign 38996, catalog 26650) puts the cent count in that same
decimal field. The 8 Dec 2026 import stored Reno13 Pro at 59900.00 EUR
and the 45W charger at 1490.00 EUR. Those strings are whole minor units
written with a trailing ".00" (or ",00"). The previous check only divided
a token made entirely of digits, so "59900" would have become 599.00 and
"59900.00" was stored unchanged. A non-zero fraction on that catalog,
such as "14.90", is already major units and is not divided.

Other catalogs stay in major units, including whole amounts (REVEL
campaign 46934, SEAT IBIZA 304 EUR a month) and large amounts (DHgate
campaign 12108, 44193.97 EUR).

Rows already saved the wrong way are corrected when they are served.
priceScale "major" is written only after the selling price was divided, or
when a previous pass already set it. An OPPO amount this pass leaves
unchanged is not marked major, so a cent count that was not converted
is not locked as euros. On this catalog a legacy whole number is still
cents when it is 1490 or more and matches the cent pattern below.
"""

from __future__ import annotations

import html
import re
from typing import Any

from utils.product_normalizer import clean_price, clean_text

# Proven integer-cent catalogs. Match either id the item or its catalog carries.
MINOR_UNIT_CAMPAIGNS = frozenset({"38996"})
MINOR_UNIT_CATALOGS = frozenset({"26650"})
PRICE_SCALE_MAJOR = "major"

_ENTITY = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z]+);")
_CAMPAIGN_IN_URL = re.compile(r"/(\d{4,6})(?=[/?#]|$)")
_CATALOG_IN_URL = re.compile(r"APIG_(\d+)")

# Text the app shows. Affiliate URLs and ids are not decoded.
USER_TEXT_FIELDS = (
    "name",
    "title",
    "fullTitle",
    "description",
    "promoTitle",
    "brand",
    "store",
    "categoryName",
    "categoryPath",
    "discount_label",
)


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


def unescape_user_text(value: Any) -> Any:
    """Decode entities in text the app already stored. Leave other strings as written."""
    if not isinstance(value, str) or not _ENTITY.search(value):
        return value
    text = value
    for _ in range(2):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def _whole_amount(raw: Any) -> bool:
    """True when the amount is a whole number of minor units.

    "59900", 59900, 59900.0, "59900.00" and "59900,00" count. "14.90" and
    "44193.97" do not. Impact types the field as a decimal string, and the
    OPPO catalog sends cents as "59900.00", not as the bare integer "59900".
    """
    if isinstance(raw, bool) or raw is None:
        return False
    if isinstance(raw, str) and not any(ch.isdigit() for ch in raw):
        return False
    price = clean_price(raw)
    if price <= 0:
        return False
    return abs(price - round(price)) <= 1e-6


def uses_minor_units(*identifiers: Any) -> bool:
    for raw in identifiers:
        token = clean_text(raw)
        if token in MINOR_UNIT_CAMPAIGNS or token in MINOR_UNIT_CATALOGS:
            return True
    return False


def impact_amount(raw: Any, *identifiers: Any) -> float:
    """Major-unit price. Divides by 100 only for proven whole-cent catalogs."""
    price = clean_price(raw)
    if price <= 0 or not uses_minor_units(*identifiers) or not _whole_amount(raw):
        return price
    return round(price / 100.0, 2)


def price_discount(new_price: float, old_price: float) -> int:
    """Percent off, only when both amounts are real and old is higher.

    A partner percentage, a rating, or a stored discount that does not match
    these two amounts is not used. The same currency is assumed because a
    product has one currency; this function does not convert.
    """
    if old_price > new_price > 0:
        pct = int(round((old_price - new_price) / old_price * 100))
        if 0 < pct < 100:
            return pct
    return 0


def _identifiers(item: dict[str, Any]) -> list[Any]:
    found: list[Any] = [
        item.get("campaignId"),
        item.get("catalogId"),
        item.get("programId"),
        item.get("CampaignId"),
        item.get("CatalogId"),
    ]
    doc_id = str(item.get("id") or "")
    if doc_id.startswith("impact_"):
        parts = doc_id.split("_")
        if len(parts) >= 2:
            found.append(parts[1])
    for key in ("affiliateUrl", "productUrl", "url"):
        url = str(item.get(key) or "")
        found.extend(_CAMPAIGN_IN_URL.findall(url))
        found.extend(_CATALOG_IN_URL.findall(url))
    return found


def legacy_stored_cents(price: float) -> bool:
    """True when an unflagged OPPO amount is still the cent count.

    Corrected shelf prices from this catalog land below 1490, or in the
    1000–1999 band without a 00 or 90 ending (1799, 1499). Dividing a
    matching cent amount does not produce another match:
    59900 → 599, 179900 → 1799, 1490 → 14.90, 7900 → 79, 200000 → 2000.
    """
    if price <= 0 or abs(price - round(price)) > 1e-6:
        return False
    amount = int(round(price))
    if amount >= 10000:
        return True
    if amount < 1490:
        return False
    if amount % 100 == 90:
        return True
    return 7900 <= amount < 10000 and amount % 100 == 0


def _scale_stored(price: float, *, minor: bool, scale: str) -> float:
    if price <= 0:
        return 0.0
    if scale == PRICE_SCALE_MAJOR or not minor or not legacy_stored_cents(price):
        return round(price, 2)
    return round(price / 100.0, 2)


def _was_converted(raw_price: float, corrected: float) -> bool:
    """True when this pass divided a cent amount into major units."""
    return raw_price > 0 and corrected > 0 and raw_price >= corrected * 50


# This live campaign reported EUR 29.99 for merchant variant 54873175556437
# although the merchant's exact US offer is USD 29.99. Quarantine prices
# until the partner feed's currency and market provenance are reconciled.
_UNVERIFIED_PRICE_CAMPAIGNS = {"18359"}
# US-labeled Lumibricks feed links Canada and Europe variants. A currency
# match alone does not establish that the specific variant ships to the US.
_UNVERIFIED_VARIANT_CAMPAIGNS = {"17189"}
# Product page defaults to the whole FLEXTAIL kit at USD 118.99 while
# the feed's USD 29.99 row names the whole kit and links to no exact variant.
# Hold this ID until the merchant feed identifies the package it prices.
_UNVERIFIED_PRICE_PRODUCTS = {"impact_47696_10025764192503"}
IMPACT_OFFER_CURRENCY_FIELDS = (
    "currency", "currencyCode", "currency_code", "catalogCurrency",
    "catalog_currency", "normalizedCurrency", "priceCurrency",
)
_IMPACT_MARKET_CURRENCIES = {"es": "EUR", "us": "USD"}


def impact_campaign_price_quarantined(campaign_id: Any, product_id: Any = "") -> bool:
    """Gate the price for a conflicting campaign or a specific ambiguous item."""
    campaign = str(campaign_id or "").strip()
    identity = str(product_id or "").strip()
    return (
        identity in _UNVERIFIED_PRICE_PRODUCTS
        or _matches_campaign_hold(campaign, identity, _UNVERIFIED_PRICE_CAMPAIGNS)
        or _matches_campaign_hold(campaign, identity, _UNVERIFIED_VARIANT_CAMPAIGNS)
    )


def _matches_campaign_hold(campaign: str, identity: str, blocked: set[str]) -> bool:
    return campaign in blocked or any(identity.startswith(f"impact_{key}_") for key in blocked)


def impact_offer_currency(item: dict[str, Any]) -> str | None:
    """Return one explicitly declared, consistent currency, never a fallback market label."""
    values = {
        str(item[key]).strip().upper()
        for key in IMPACT_OFFER_CURRENCY_FIELDS
        if item.get(key) is not None and str(item[key]).strip()
    }
    if len(values) != 1:
        return None
    code = next(iter(values))
    if not re.fullmatch(r"[A-Z]{3}", code):
        return None
    merchant = str(item.get("merchantDefaultCurrency") or "").strip().upper()
    return code if not merchant or merchant == code else None


def unavailable_stock(value: Any) -> bool:
    """Only treat explicitly unavailable offer states as unavailable."""
    if value is False:
        return True
    raw = str(value if value is not None else "").strip().lower()
    raw = re.sub(r"^https?://(?:www\.)?schema\.org/", "", raw)
    return re.sub(r"[^a-z0-9]", "", raw) in {
        "outofstock", "oos", "unavailable", "soldout", "notinstock",
        "discontinued", "false", "n", "no", "0",
    }


def impact_offer_exclusion_reason(item: dict[str, Any], market: str) -> str | None:
    if str(item.get("source") or "").strip().lower() not in {"impact_api", "impact"}:
        return None
    identity = str(item.get("id") or "").strip()
    campaign = str(item.get("campaignId") or "").strip()
    if identity in _UNVERIFIED_PRICE_PRODUCTS or _matches_campaign_hold(
        campaign, identity, _UNVERIFIED_VARIANT_CAMPAIGNS
    ):
        return "merchant_variant_unverified"
    if _matches_campaign_hold(campaign, identity, _UNVERIFIED_PRICE_CAMPAIGNS):
        return "merchant_currency_unverified"
    code = impact_offer_currency(item)
    if code is None:
        return "missing_or_conflicting_offer_currency"
    expected = _IMPACT_MARKET_CURRENCIES.get(str(market).strip().lower())
    return "offer_currency_market_mismatch" if expected and code != expected else None


def present_stored_catalog(raw: dict[str, Any]) -> dict[str, Any]:
    """Major-unit prices and decoded text for one stored or imported row.

    Does not convert currency, invent a rating, or delete fields. A discount
    is kept only when it is the gap between oldPrice and newPrice. priceScale
    major is set only when this pass divided the selling price, or a previous
    pass already did. An OPPO amount that is still the cent count is left
    unmarked so it is not locked as corrected.
    """
    item = dict(raw)
    minor = uses_minor_units(*_identifiers(item))
    scale = clean_text(item.get("priceScale"))
    raw_new = clean_price(item.get("newPrice") if item.get("newPrice") not in (None, "") else item.get("price"))
    raw_old = clean_price(item.get("oldPrice"))
    new = _scale_stored(raw_new, minor=minor, scale=scale)
    old = _scale_stored(raw_old, minor=minor, scale=scale)
    item["newPrice"] = new
    if item.get("oldPrice") not in (None, ""):
        item["oldPrice"] = old
    if "price" in item:
        item["price"] = new
    item["discount"] = price_discount(new, old)
    if scale == PRICE_SCALE_MAJOR or _was_converted(raw_new, new):
        item["priceScale"] = PRICE_SCALE_MAJOR
    for key in USER_TEXT_FIELDS:
        if key not in item:
            continue
        decoded = unescape_user_text(item.get(key))
        if decoded != item.get(key):
            item[key] = decoded
    return item


def storage_patch(raw: dict[str, Any]) -> dict[str, Any]:
    """Fields to merge onto an existing document. Empty when nothing is wrong."""
    corrected = present_stored_catalog(raw)
    patch: dict[str, Any] = {}
    for key in ("newPrice", "oldPrice", "discount"):
        if key not in corrected:
            continue
        if clean_price(corrected.get(key)) != clean_price(raw.get(key)):
            patch[key] = corrected[key]
    if (
        corrected.get("priceScale") == PRICE_SCALE_MAJOR
        and raw.get("priceScale") != PRICE_SCALE_MAJOR
        and "newPrice" in patch
    ):
        patch["priceScale"] = PRICE_SCALE_MAJOR
    for key in USER_TEXT_FIELDS:
        if key not in raw or not isinstance(raw.get(key), str):
            continue
        if corrected.get(key) != raw.get(key):
            patch[key] = corrected[key]
    if "price" in raw and "newPrice" in patch:
        patch["price"] = patch["newPrice"]
    return patch
