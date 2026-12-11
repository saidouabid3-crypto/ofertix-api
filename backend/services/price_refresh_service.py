"""Refresh catalog prices from public product pages and mark stale ones."""

from __future__ import annotations

from html.parser import HTMLParser
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from core.firebase import db
from core.ssrf import assert_public_http_url
from importers.impact_prices import impact_offer_currency

logger = logging.getLogger("ofertix.price_refresh")

_STALE_DAYS = int(os.getenv("PRICE_STALE_DAYS", "7") or 7)
_NAMESPACES = ("product:price", "og:price")
_AMOUNT = re.compile(r"[0-9]{1,6}(?:[.,][0-9]{1,2})?")
_CURRENCY = re.compile(r"[A-Z]{3}")


class _PriceMetadata(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, set[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        fields = {key: value or "" for key, value in attrs}
        key = (fields.get("property") or fields.get("name") or "").lower().strip()
        if key in {f"{ns}:{field}" for ns in _NAMESPACES for field in ("amount", "currency")}:
            self.values.setdefault(key, set()).add(fields.get("content", "").strip())


def _parse_amount(raw: str) -> float | None:
    if not _AMOUNT.fullmatch(raw):
        return None
    price = float(raw.replace(",", "."))
    return price if 0 < price <= 100_000 else None


def extract_price(html: str, *, expected_currency: str) -> float | None:
    """Use only a single consistent, explicitly currency-tagged product price."""
    parser = _PriceMetadata()
    parser.feed(html or "")
    quotes = set()
    for namespace in _NAMESPACES:
        amounts = parser.values.get(f"{namespace}:amount")
        currencies = parser.values.get(f"{namespace}:currency")
        if amounts is None and currencies is None:
            continue
        prices = {_parse_amount(a) for a in amounts or ()}
        codes = {c.upper() for c in currencies or ()}
        if len(prices) != 1 or None in prices or len(codes) != 1:
            return None
        code = next(iter(codes))
        if not _CURRENCY.fullmatch(code) or code != expected_currency:
            return None
        quotes.update(prices)
    return next(iter(quotes)) if len(quotes) == 1 else None


def fetch_public_price(url: str, *, expected_currency: str) -> float | None:
    safe = assert_public_http_url(url)
    # A redirect can select a different regional storefront or product variant.
    with httpx.Client(timeout=12.0, follow_redirects=False) as client:
        response = client.get(safe, headers={"User-Agent": "OfertixPriceBot/1.0"})
        if response.status_code != 200:
            return None
        if "text/html" not in response.headers.get("content-type", "").lower():
            return None
        return extract_price(response.text, expected_currency=expected_currency)


def _product_url(data: dict[str, Any]) -> str:
    return str(data.get("productUrl") or data.get("affiliateUrl") or data.get("url") or "").strip()


def _iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def refresh_batch(limit: int = 50) -> dict[str, int]:
    if db is None:
        return {"checked": 0, "updated": 0, "stale": 0, "errors": 1}
    checked = updated = stale = errors = 0
    docs = list(db.collection("products").limit(max(1, min(limit, 200))).stream())
    now = datetime.now(timezone.utc)
    for doc in docs:
        checked += 1
        data = doc.to_dict() or {}
        # Partner feed prices must be updated by their importer, not a generic page fetch.
        if (
            str(doc.id).startswith("impact_")
            or str(data.get("source") or "").strip().lower() in {"impact", "impact_api"}
        ):
            continue
        currency = impact_offer_currency(data)
        url = _product_url(data)
        patch: dict[str, Any] = {"lastPriceCheckAt": now.isoformat()}
        try:
            price = fetch_public_price(url, expected_currency=currency) if currency and url.startswith("http") else None
        except Exception:
            logger.info("Price refresh skipped unsafe or failed URL for %s", doc.id)
            price = None
            errors += 1
        if price is not None:
            patch.update(
                {
                    "previousPrice": data.get("newPrice"),
                    "newPrice": price,
                    "livePrice": price,
                    "livePriceCurrency": currency,
                    "priceFreshness": "live",
                    "priceUpdatedAt": now.isoformat(),
                }
            )
        else:
            checked_at = _iso(data.get("priceUpdatedAt"))
            if checked_at is None or now - checked_at > timedelta(days=_STALE_DAYS):
                patch["priceFreshness"] = "stale"
        try:
            doc.reference.update(patch)
            updated += int(price is not None)
            stale += int(patch.get("priceFreshness") == "stale")
        except Exception:
            errors += 1
    return {"checked": checked, "updated": updated, "stale": stale, "errors": errors}
