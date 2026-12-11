"""Refresh catalog prices from public product pages and mark stale ones."""

from __future__ import annotations

from html.parser import HTMLParser
import json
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


class _StructuredProducts(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: list[str] = []
        self._active = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and str(dict(attrs).get("type") or "").lower().strip() == "application/ld+json":
            self._active = len(self.scripts) < 40
            if self._active:
                self.scripts.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._active = False

    def handle_data(self, data: str) -> None:
        if self._active and len(self.scripts[-1]) + len(data) <= 200_000:
            self.scripts[-1] += data


def _identifier(value: Any) -> str:
    return str(value).strip() if type(value) in (str, int) else ""


def _gtins(row: dict[str, Any]) -> set[str]:
    return {
        code for key in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14", "ean", "upc", "barcode")
        if (code := _identifier(row.get(key))).isascii() and code.isdecimal() and len(code) in {8, 12, 13, 14}
    }


def _schema_type(value: Any, expected: str) -> bool:
    values = value if isinstance(value, list) else [value]
    return any(v in (expected, f"https://schema.org/{expected}", f"http://schema.org/{expected}") for v in values)


def extract_exact_offer_price(html: str, *, expected_currency: str, expected_offer: dict[str, Any]) -> float | None:
    """Only update a quote when a buyable merchant variant matches known identifiers."""
    sku = _identifier(expected_offer.get("sku") or expected_offer.get("SKU"))
    identifiers = _gtins(expected_offer)
    if not sku and not identifiers:
        return None
    parser = _StructuredProducts()
    parser.feed(html or "")
    quotes: set[float] = set()
    for block in parser.scripts:
        try:
            root = json.loads(block)
        except (ValueError, RecursionError):
            continue
        nodes = root if isinstance(root, list) else [root]
        for container in nodes:
            if not isinstance(container, dict):
                continue
            graph = container.get("@graph")
            for node in [container, *(graph if isinstance(graph, list) else [])]:
                if not isinstance(node, dict) or not _schema_type(node.get("@type"), "Product"):
                    continue
                actual_sku = _identifier(node.get("sku"))
                actual_gtins = _gtins(node)
                sku_matches = bool(sku and sku == actual_sku)
                gtin_matches = bool(identifiers & actual_gtins)
                if not (sku_matches or gtin_matches):
                    continue
                if (sku and actual_sku and not sku_matches) or (identifiers and actual_gtins and not gtin_matches):
                    return None
                offers = node.get("offers")
                candidates = offers if isinstance(offers, list) else [offers]
                if not candidates:
                    return None
                for offer in candidates:
                    if (
                        not isinstance(offer, dict)
                        or not _schema_type(offer.get("@type"), "Offer")
                        or offer.get("seller") is not None
                        or offer.get("eligibleQuantity") is not None
                        or offer.get("addOn") is not None
                        or offer.get("priceCurrency") != expected_currency
                        or not _schema_type(offer.get("availability"), "InStock")
                    ):
                        return None
                    price = _parse_amount(_identifier(offer.get("price")))
                    if price is None and type(offer.get("price")) is float:
                        price = _parse_amount(str(offer["price"]))
                    if price is None:
                        return None
                    quotes.add(price)
    return next(iter(quotes)) if len(quotes) == 1 else None


def fetch_public_price(
    url: str, *, expected_currency: str, expected_offer: dict[str, Any],
) -> float | None:
    safe = assert_public_http_url(url)
    # A redirect can select a different regional storefront or product variant.
    with httpx.Client(timeout=12.0, follow_redirects=False) as client:
        response = client.get(safe, headers={"User-Agent": "OfertixPriceBot/1.0"})
        if response.status_code != 200:
            return None
        if "text/html" not in response.headers.get("content-type", "").lower():
            return None
        return extract_exact_offer_price(
            response.text, expected_currency=expected_currency, expected_offer=expected_offer,
        )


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
            has_identity = _identifier(data.get("sku") or data.get("SKU")) or _gtins(data)
            price = (
                fetch_public_price(url, expected_currency=currency, expected_offer=data)
                if currency and has_identity and url.startswith("http") else None
            )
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
