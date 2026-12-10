"""Validate the ProDirect Sport ES Impact export; no account credentials required.

The same portable parser serves offline review and the isolated read-only app
preview. Shipping is never inferred from an empty feed field.
"""
from __future__ import annotations

import base64
import csv
import gzip
import io
import json
import logging
import os
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from services.offer_comparison import canonical_gtin

STORE = "ProDirect Sport ES"
ENV_KEY = "ALVENOOK_QA_PRODIRECT_GZIP"
STAGING_HOST = "alvenook-release-staging.onrender.com"
_IMG = re.compile(r"/s/files/1/0781/2900/4760/files/[A-Za-z0-9._%~-]+\.(?:png|jpe?g|webp)", re.IGNORECASE)
_PATH = re.compile(r"/products/[A-Za-z0-9-]+")
_SKU = re.compile(r"[A-Za-z0-9_-]{1,70}")
_LOG = logging.getLogger(__name__)


def _price(value: Any) -> str | None:
    try:
        price = Decimal(str(value).strip())
        if price.is_finite() and 0 < price <= 3000 and price.quantize(Decimal("0.01")) == price:
            return format(price.quantize(Decimal("0.01")), "f")
    except (InvalidOperation, ValueError):
        pass
    return None


def _direct_link(value: Any) -> str | None:
    try:
        track = urlsplit(str(value or "").strip())
        if track.scheme != "https" or track.netloc != "prodirectsportes.pxf.io":
            return None
        values = parse_qs(track.query).get("u", [])
        if len(values) != 1:
            return None
        return _validated_direct_link(values[0])
    except ValueError:
        return None


def _validated_direct_link(value: Any) -> str | None:
    try:
        target = urlsplit(str(value or "").strip())
        q = parse_qs(target.query).get("variant", [])
        if (target.scheme != "https" or target.netloc != "www.prodirectsport.es"
            or not _PATH.fullmatch(target.path) or len(q) != 1
            or not re.fullmatch(r"[0-9]{8,18}", q[0])):
            return None
        return urlunsplit(("https", target.netloc, target.path, urlencode({"variant": q[0]}), ""))
    except ValueError:
        return None


def _photo(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        img = urlsplit(value.strip())
        if img.scheme == "https" and img.netloc == "cdn.shopify.com" and _IMG.fullmatch(img.path):
            q = parse_qs(img.query).get("v", [])
            timestamp = urlencode({"v": q[0]}) if len(q) == 1 and q[0].isdigit() else ""
            return urlunsplit(("https", img.netloc, img.path, timestamp, ""))
    except ValueError:
        pass
    return None


def compact_row(row: dict[str, Any]) -> list[str] | None:
    """One purchasable Spanish variant, not a parent model or converted price."""
    if (str(row.get("Currency", "")).strip() != "EUR"
        or str(row.get("Stock Availability", "")).strip().upper() != "Y"
        or str(row.get("Condition", "")).strip().lower() != "new"):
        return None
    keys = {g for f in ("EAN", "UPC") if (g := canonical_gtin(row.get(f)))}
    if not keys or len(keys) != 1:
        return None
    sku = str(row.get("Unique Merchant SKU", "")).strip()
    title = str(row.get("Product Name", "")).strip()[:150]
    size = str(row.get("Size", "")).strip()[:24]
    brand = str(row.get("Manufacturer", "")).strip()[:45]
    price = _price(row.get("Current Price"))
    link = _direct_link(row.get("Product URL"))
    image = _photo(row.get("Image URL"))
    if not (_SKU.fullmatch(sku) and title and price and link and image):
        return None
    # Keep data as strings to preserve leading barcode zeros and exact cents.
    return [sku, keys.pop(), title, size, brand, price, link, image]


def source_rows(path: str | Path) -> Iterator[dict[str, str]]:
    """Read Impact's gzip tab format, including multibyte Spanish text."""
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src, delimiter="\t")
        headers = set(reader.fieldnames or [])
        if not {"Unique Merchant SKU", "Product Name", "Current Price", "EAN", "UPC", "Currency"} <= headers:
            raise ValueError("Unexpected ProDirect catalog format")
        yield from reader


def _render(item: Any, stamp: str) -> dict[str, Any] | None:
    if not isinstance(item, list) or len(item) != 8 or not all(isinstance(s, str) for s in item):
        return None
    sku, gtin, title, size, brand, raw_price, product_url, raw_photo = item
    price, link, image = _price(raw_price), _validated_direct_link(product_url), _photo(raw_photo)
    if not (_SKU.fullmatch(sku) and canonical_gtin(gtin) == gtin and title.strip() and price and link and image):
        return None
    title = title.strip()[:150] + (f" · Talla {size[:24]}" if size else "")
    return {
        "id": f"prodirect_es_{sku}", "gtin": gtin, "name": title, "fullTitle": title,
        "brand": brand[:45], "size": size[:24], "store": STORE, "source": "impact",
        "category": "sports", "categoryGroup": "sports", "categoryConfidence": 0.9,
        "newPrice": float(price), "oldPrice": 0.0, "discount": 0, "currency": "EUR",
        "priceType": "one_time", "priceAccuracy": "estimated", "priceSource": "feed",
        "priceConfidence": "confirmed", "finalPriceInStore": True,
        "affiliateUrl": link, "productUrl": link, "mobileAffiliateUrl": link,
        "image": image, "mainImage": image, "images": [image],
        "countryCode": "es", "country": "es", "availableCountries": ["es"], "shipsTo": ["es"],
        "status": "active", "visibleToUsers": True, "publicVisible": True, "isExpired": False,
        "admissionStatus": "approved", "qualityFlags": [], "riskLevel": "low",
        "updatedAt": stamp, "feedUpdatedAt": stamp,
    }


@lru_cache(maxsize=1)
def _load(encoded: str) -> tuple[datetime | None, list[dict[str, Any]]]:
    if len(encoded) > 48_000:
        return None, []
    try:
        raw = base64.b64decode(encoded, validate=True)
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as z:
            b = z.read(800_001)
        if len(b) > 800_000:
            return None, []
        data = json.loads(b)
        if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
            return None, []
        stamp = datetime.fromisoformat(data["at"])
        if stamp.tzinfo is None:
            return None, []
        result = []
        barcodes: set[str] = set()
        for item in data["rows"][:400]:
            if (r := _render(item, stamp.isoformat())) and r["gtin"] not in barcodes:
                barcodes.add(r["gtin"])
                result.append(r)
        return stamp, result
    except (OSError, EOFError, KeyError, TypeError, ValueError):
        _LOG.warning("Invalid ProDirect guest preview catalog")
        return None, []


def staging_rows() -> list[dict[str, Any]]:
    if os.getenv("RENDER_EXTERNAL_HOSTNAME") != STAGING_HOST:
        return []
    value = os.getenv(ENV_KEY, "").strip()
    if not value:
        return []
    stamp, rows = _load(value)
    now = datetime.now(timezone.utc)
    if stamp is None or not now - timedelta(hours=72) <= stamp <= now + timedelta(minutes=5):
        return []
    return [dict(row) for row in rows]
