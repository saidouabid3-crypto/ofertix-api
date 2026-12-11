from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from core.market_config import SUPPORTED_MARKETS, known_market
from importers.impact_prices import (
    IMPACT_OFFER_CURRENCY_FIELDS,
    impact_offer_currency,
    impact_offer_exclusion_reason,
    present_stored_catalog,
    unavailable_stock,
)
from utils.market_filter import item_available_for_country, normalize_item_market_fields
from utils.product_standard import normalize_product


PUBLIC_PRODUCT_STATUSES = {
    "active",
    "approved",
    "published",
    "trusted",
    "needs_review",
}

_PRESERVED_CATALOG_FIELDS = (
    "status",
    "visibleToUsers",
    "isExpired",
    "adminIssue",
)
_PRIVATE_PUBLIC_PRODUCT_FIELDS = {
    "adminIssue",
    "adminNotes",
    "hiddenReason",
    "internalNotes",
    "moderationNotes",
    "moderationReason",
    "rejectedReason",
    "rejectionReason",
}


_IMAGE_FIELDS = ("image", "mainImage", "imageUrl", "image_url", "thumbnail")


def _https(value: Any) -> Any:
    if isinstance(value, str) and value.lower().startswith("http://"):
        return "https://" + value[7:]
    return value


def secure_image_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Serve images over https; Android blocks cleartext http by default."""
    for key in _IMAGE_FIELDS:
        if key in item:
            item[key] = _https(item[key])
    if isinstance(item.get("images"), list):
        item["images"] = [_https(url) for url in item["images"]]
    return item


def prepare_public_product(raw: dict[str, Any], market: str) -> dict[str, Any]:
    """Normalize display fields without overwriting stored catalog decisions.

    Prices already stored as cents, and HTML entities already stored in
    titles or descriptions, are corrected here so a capped import cannot
    leave the app showing them.
    """
    source = dict(raw)
    presented = present_stored_catalog(source)
    item = normalize_product(
        normalize_item_market_fields(presented, fallback_country=market),
        fallback_country=market,
    )
    if str(source.get("source") or "").strip().lower() in {"impact_api", "impact"}:
        # The normalizer defaults unknown prices to EUR for old non-feed
        # records. Keep missing or conflicted Impact prices unknown.
        currency = impact_offer_currency(source)
        if currency is None:
            # Do not let a conflicting alias survive and become the only
            # detectable currency after the normalized field is cleared.
            for field in IMPACT_OFFER_CURRENCY_FIELDS:
                item.pop(field, None)
        item["currency"] = currency
    for key in _PRESERVED_CATALOG_FIELDS:
        if key in source:
            item[key] = source[key]
    return secure_image_fields(item)


def public_product_exclusion_reason(item: dict[str, Any], market: str) -> str | None:
    source = str(item.get("source") or "").strip().lower()
    store = str(item.get("store") or "").strip().lower()
    if source == "aliexpress" or "aliexpress" in store or store.startswith("ae-"):
        return "blocked_store"
    if str(item.get("trustStatus") or "").strip().lower() in {"quarantined", "blocked", "rejected", "hidden"}:
        return "blocked_catalog_trust_status"
    if item.get("publicVisible") is False:
        return "publicVisible:false"
    if item.get("isExpired") is True:
        return "expired"
    if unavailable_stock(item.get("stockAvailability")):
        return "out_of_stock"
    issue = impact_offer_exclusion_reason(item, market)
    if issue:
        return issue

    if source == "impact_api" and str(item.get("campaignId") or "") == "27940":
        # A partial ProDirect sweep never deletes unseen documents. Do not
        # keep showing their old price indefinitely if the feed stops moving.
        try:
            stamp = datetime.fromisoformat(
                str(item.get("feedUpdatedAt") or "").replace("Z", "+00:00")
            )
            now = datetime.now(timezone.utc)
            if not now - timedelta(hours=72) <= stamp <= now + timedelta(minutes=5):
                return "stale_prodirect_feed"
        except (ValueError, TypeError):
            return "stale_prodirect_feed"

    status = str(item.get("status") or "active").strip().lower()
    if status not in PUBLIC_PRODUCT_STATUSES:
        return f"status:{status or '(empty)'}"
    if item.get("active") is False or item.get("isActive") is False:
        return "active:false"
    if item.get("visibleToUsers") is False:
        return "visibleToUsers:false"
    if not item.get("image") and not item.get("mainImage"):
        return "missing_image"
    try:
        price = float(item.get("newPrice") or item.get("price") or 0)
    except (TypeError, ValueError):
        price = 0
    if not isfinite(price) or price <= 0:
        return "missing_price"
    if not item_available_for_country(item, market):
        return "country_mismatch"
    if str(item.get("categoryGroup") or item.get("category")).lower() == "kitchen":
        haystack = f"{item.get('name', '')} {item.get('description', '')}".lower()
        negatives = {
            "shoe",
            "sneaker",
            "ring",
            "jewelry",
            "earring",
            "necklace",
            "watch",
            "phone",
            "dress",
            "pants",
            "bag",
        }
        if any(word in haystack for word in negatives):
            return "invalid_kitchen_category"
    return None


def is_usable_public_product(item: dict[str, Any], market: str) -> bool:
    return public_product_exclusion_reason(item, market) is None


def alert_price_quote(raw: dict[str, Any], market: str, currency: str = "") -> tuple[float, str] | None:
    """Resolve a current, eligible catalogue amount; never reuse an alert's old price."""
    selected = known_market(market)
    if selected in {None, "other"}:
        return None
    declared = impact_offer_currency(raw)
    if not declared or declared != SUPPORTED_MARKETS[selected]["currency"]:
        return None
    requested = str(currency or "").strip().upper()
    if requested and declared != requested:
        return None
    item = prepare_public_product(raw, selected)
    if not is_usable_public_product(item, selected):
        return None
    return float(item.get("newPrice") or item.get("price")), declared


def sanitize_public_product(item: dict[str, Any]) -> dict[str, Any]:
    public_item = {}
    for key, value in item.items():
        normalized_key = key.lower().replace("_", "")
        if key in _PRIVATE_PUBLIC_PRODUCT_FIELDS:
            continue
        if normalized_key.startswith(("admin", "internal", "moderation")):
            continue
        public_item[key] = value
    return public_item
