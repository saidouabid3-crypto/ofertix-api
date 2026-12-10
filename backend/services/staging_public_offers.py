"""Small, read-only merchant catalog for the isolated guest preview.

Only this exact staging installation uses it, and only when it has no private
catalog. No credentials, account data, user terms, or scan codes are sent to the
public upstream. A merchant listing is not a guarantee of checkout price/stock.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx

from services.public_product_service import has_explicit_catalog_currency, sanitize_public_product
from services.prodirect_spain_catalog import staging_rows
from services.staging_us_catalog import staging_rows as us_staging_rows

_STAGING_HOST = "alvenook-release-staging.onrender.com"
_PUBLIC_FEED = "https://ofertix-api.onrender.com/products"
_MERCHANT_SKU = re.compile(r"impact_38996_([0-9]{10})")
_logger = logging.getLogger(__name__)
_CDN_PATH = re.compile(r"/(?:epb|media)/[A-Za-z0-9/_-]+\.(?:png|jpe?g|webp)", re.IGNORECASE)
_PHOTO_MAP = Path(__file__).resolve().parents[1] / "data" / "staging_oppo_product_images.json"
_lock = Lock()
_cached: list[dict[str, Any]] | None = None
_next_poll = 0.0
_snapshot_time = 0.0


def enabled() -> bool:
    return os.getenv("RENDER_EXTERNAL_HOSTNAME") == _STAGING_HOST


def _merchant_link(row: dict[str, Any], sku: str) -> str | None:
    try:
        tracking = urlsplit(str(row.get("affiliateUrl") or ""))
        if tracking.scheme != "https" or tracking.netloc != "oppoes.pxf.io":
            return None
        target = urlsplit(parse_qs(tracking.query).get("u", [""])[0])
        if target.scheme != "https" or target.netloc != "www.oppo.com":
            return None
        if not re.fullmatch(r"/es/product/[A-Za-z0-9.-]+", target.path):
            return None
        if parse_qs(target.query).get("sku") != [sku]:
            return None
        # Preview links are direct and retain only the verified variant.
        return urlunsplit((target.scheme, target.netloc, target.path, urlencode({"sku": sku}), ""))
    except ValueError:
        return None


def _oppo_image(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https" and url.netloc == "opsg-imgcdn-eu.heytapimg.com"
            and _CDN_PATH.fullmatch(url.path) and not url.query and not url.fragment
        ):
            return value
    except ValueError:
        pass
    return None


@lru_cache(maxsize=1)
def _reviewed_photos() -> dict[str, str]:
    # The companion map is extracted from the official product page's exact
    # SKU imageLibrary, not the page-wide gallery (which mixes colors).
    try:
        payload = json.loads(_PHOTO_MAP.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {
                sku: image for sku, value in payload.items()
                if re.fullmatch(r"[0-9]{10}", sku) and (image := _oppo_image(value))
            }
    except (OSError, ValueError):
        _logger.warning("Reviewed OPPO photos unavailable")
    return {}


def _trusted_row(row: Any, now: datetime) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    match = _MERCHANT_SKU.fullmatch(str(row.get("id") or ""))
    if (
        not match or row.get("store") != "OPPO" or row.get("source") != "impact_api"
        or row.get("priceSource") != "feed" or row.get("priceScale") != "major"
        or row.get("priceConfidence") != "confirmed"
        or not has_explicit_catalog_currency(row, "EUR")
        or str(row.get("countryCode") or "").lower() != "es"
        or row.get("availableCountries") != ["es"]
        or row.get("status") != "active" or row.get("visibleToUsers") is not True
        or row.get("isExpired") is not False
        or row.get("pricePeriod") or row.get("priceType") not in (None, "", "one_time")
    ):
        return None
    price = row.get("newPrice")
    if type(price) not in (int, float) or not math.isfinite(price) or not 1 <= price <= 3000:
        return None
    try:
        stamp = datetime.fromisoformat(str(row.get("updatedAt") or "").replace("Z", "+00:00"))
        if not now - timedelta(hours=36) <= stamp <= now + timedelta(minutes=5):
            return None
    except (TypeError, ValueError):
        return None
    link = _merchant_link(row, match[1])
    if not link:
        return None
    # Reject product-page HTML disguised as an image. Instead prefer the
    # reviewed image for the identical variant, or an official feed image.
    image = (
        _reviewed_photos().get(match[1])
        or _oppo_image(row.get("mainImage"))
        or _oppo_image(row.get("image"))
    )
    if not image:
        return None
    # Neither a promotional reference price nor a live stock guarantee is
    # justified by this feed alone. Keep the listing price and its provenance.
    return sanitize_public_product({
        **row, "affiliateUrl": link, "mobileAffiliateUrl": link,
        "image": image, "mainImage": image, "images": [image],
        "oldPrice": 0, "discount": 0, "priceAccuracy": "estimated",
    })


def _oppo_rows(market: str) -> list[dict[str, Any]] | None:
    """None means unavailable; [] means this preview has no such market."""
    global _cached, _next_poll, _snapshot_time
    if not enabled():
        return None
    if market != "es":
        return []
    with _lock:
        now = monotonic()
        if now < _next_poll:
            return deepcopy(_cached) if now - _snapshot_time <= 600 else None
        try:
            response = httpx.get(
                _PUBLIC_FEED,
                params={"country": "es", "store": "oppo", "limit": 40},
                headers={"User-Agent": "ALVENOOK-Preview/1.0 (https://alvenook.com)"},
                follow_redirects=False,
                timeout=7.0,
            )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                payload = payload["data"]
            if not isinstance(payload, dict) or not isinstance(payload.get("products"), list):
                raise ValueError("Invalid public catalog payload")
            stamp = datetime.now(timezone.utc)
            accepted = [
                item for raw in payload["products"][:40]
                if (item := _trusted_row(raw, stamp)) is not None
            ]
        except (httpx.HTTPError, ValueError):
            _logger.warning("Staging public merchant feed unavailable")
            _next_poll = monotonic() + 30
            return deepcopy(_cached) if monotonic() - _snapshot_time <= 600 else None
        _cached = accepted
        _snapshot_time = monotonic()
        _next_poll = _snapshot_time + 180
        return deepcopy(_cached)


def rows_for_market(market: str) -> list[dict[str, Any]] | None:
    """Merge independent merchant feeds; a failed OPPO fetch cannot hide ProDirect."""
    if not enabled():
        return None
    if market == "us":
        return us_staging_rows()
    if market != "es":
        return []
    sports = staging_rows()
    oppo = _oppo_rows(market)
    if oppo is None and not sports:
        return None
    return [*(oppo or []), *sports]
