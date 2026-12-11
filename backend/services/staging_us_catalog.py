"""Small, time-limited USD preview. Never enabled on the public deployment."""
from __future__ import annotations

import json
import os
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from services.offer_comparison import canonical_gtin

ENV_KEY = "ALVENOOK_QA_US_OFFERS"
STAGING_HOST = "alvenook-release-staging.onrender.com"
_STORES = {
    "bcp": ("Best Choice Products", "bestchoiceproducts.com", "home"),
    "lumibricks": ("Lumibricks", "www.lumibricks.com", "toys"),
}
_PATH = re.compile(r"/products/[A-Za-z0-9-]+")
_ID = re.compile(r"[0-9]{8,18}")
_IMG = re.compile(r"/(?:s/files/[0-9/]+/|cdn/shop/)[A-Za-z0-9/_.,%~-]+\.(?:png|jpe?g|webp)", re.IGNORECASE)


def _render(item: object, stamp: str) -> dict | None:
    if not isinstance(item, dict):
        return None
    merchant = item.get("merchant")
    if (
        not isinstance(merchant, str) or merchant not in _STORES
        or item.get("market") != "us" or item.get("currency") != "USD"
    ):
        return None
    if item.get("inStock") is not True:
        return None
    brand, host, category = _STORES[merchant]
    variant = str(item.get("variant") or "")
    name = item.get("name")
    if not isinstance(name, str):
        return None
    title = name.strip()[:150]
    barcode = str(item.get("gtin") or "").strip()
    if not title or not _ID.fullmatch(variant) or (barcode and canonical_gtin(barcode) != barcode):
        return None
    try:
        price = Decimal(str(item.get("price")))
        product = urlsplit(str(item.get("url") or ""))
        pic = urlsplit(str(item.get("image") or ""))
        if not (price.is_finite() and 0 < price <= 3000 and price.quantize(Decimal("0.01")) == price):
            return None
        if not (product.scheme == "https" and product.netloc == host and _PATH.fullmatch(product.path)
                and parse_qs(product.query).get("variant") == [variant]):
            return None
        if not (pic.scheme == "https" and pic.netloc == "cdn.shopify.com" and _IMG.fullmatch(pic.path)):
            return None
    except (InvalidOperation, ValueError):
        return None
    link = urlunsplit(("https", host, product.path, urlencode({"variant": variant}), ""))
    image = urlunsplit(("https", pic.netloc, pic.path, "", ""))
    return {
        "id": f"impact_us_{merchant}_{variant}", "name": title, "fullTitle": title,
        **({"gtin": barcode} if barcode else {}),
        "store": brand, "brand": brand, "source": "impact",
        "category": category, "categoryGroup": category, "categoryConfidence": 0.9,
        "newPrice": float(price), "oldPrice": 0.0, "discount": 0, "currency": "USD",
        "priceType": "one_time", "priceAccuracy": "estimated", "priceSource": "feed",
        "priceConfidence": "confirmed", "finalPriceInStore": True,
        "affiliateUrl": link, "productUrl": link, "mobileAffiliateUrl": link,
        "image": image, "mainImage": image, "images": [image],
        "countryCode": "us", "country": "us", "availableCountries": ["us"], "shipsTo": ["us"],
        "status": "active", "visibleToUsers": True, "publicVisible": True, "isExpired": False,
        "admissionStatus": "approved", "qualityFlags": [], "riskLevel": "low",
        "updatedAt": stamp, "feedUpdatedAt": stamp,
    }


@lru_cache(maxsize=1)
def _load(raw: str) -> tuple[datetime | None, list[dict]]:
    if len(raw) > 30_000:
        return None, []
    try:
        data = json.loads(raw)
        stamp = datetime.fromisoformat(data["at"])
        if stamp.tzinfo is None or not isinstance(data["rows"], list):
            return None, []
        rows = {}
        for item in data["rows"][:24]:
            if row := _render(item, stamp.isoformat()):
                rows.setdefault(row["id"], row)
        return stamp, list(rows.values())
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None, []


def staging_rows() -> list[dict]:
    if os.getenv("RENDER_EXTERNAL_HOSTNAME") != STAGING_HOST:
        return []
    raw = os.getenv(ENV_KEY, "").strip()
    if not raw:
        return []
    stamp, rows = _load(raw)
    now = datetime.now(timezone.utc)
    if stamp is None or not now - timedelta(hours=24) <= stamp <= now + timedelta(minutes=5):
        return []
    return deepcopy(rows)
