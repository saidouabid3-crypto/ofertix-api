"""Refresh catalog prices from public product pages and mark stale ones."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from core.firebase import db
from core.ssrf import assert_public_http_url

logger = logging.getLogger("ofertix.price_refresh")

_PRICE_RE = re.compile(
    r"(?:product:price:amount|itemprop=[\"']price[\"'][^>]*content=[\"']|og:price:amount[\"'] content=[\"'])([0-9]+(?:[.,][0-9]{1,2})?)",
    re.I,
)
_STALE_DAYS = int(os.getenv("PRICE_STALE_DAYS", "7") or 7)


def _parse_amount(raw: str) -> float | None:
    text = raw.strip().replace(" ", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        value = float(text)
    except ValueError:
        return None
    if value <= 0 or value > 100_000:
        return None
    return round(value, 2)


def extract_price(html: str) -> float | None:
    match = _PRICE_RE.search(html or "")
    if not match:
        loose = re.search(r"([0-9]{1,5}[.,][0-9]{2})", html or "")
        if not loose:
            return None
        return _parse_amount(loose.group(1))
    return _parse_amount(match.group(1))


def fetch_public_price(url: str) -> float | None:
    safe = assert_public_http_url(url)
    current = safe
    with httpx.Client(timeout=12.0, follow_redirects=False) as client:
        for _ in range(3):
            response = client.get(current, headers={"User-Agent": "OfertixPriceBot/1.0"})
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location") or ""
                current = assert_public_http_url(location if location.startswith("http") else f"{safe}{location}")
                continue
            if response.status_code >= 400:
                return None
            return extract_price(response.text)
    return None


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
        url = _product_url(data)
        patch: dict[str, Any] = {"lastPriceCheckAt": now.isoformat()}
        try:
            price = fetch_public_price(url) if url.startswith("http") else None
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
                    "priceFreshness": "live",
                    "priceUpdatedAt": now.isoformat(),
                }
            )
            updated += 1
        else:
            checked_at = _iso(data.get("priceUpdatedAt") or data.get("lastPriceCheckAt"))
            if checked_at is None or now - checked_at > timedelta(days=_STALE_DAYS):
                patch["priceFreshness"] = "stale"
                stale += 1
        try:
            doc.reference.update(patch)
        except Exception:
            errors += 1
    return {"checked": checked, "updated": updated, "stale": stale, "errors": errors}
