"""Public barcode fallback. Open Food Facts has no price, so none is invented."""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger("ofertix.off")

_API = "https://world.openfoodfacts.org/api/v2/product/{code}.json"


def lookup_barcode(code: str) -> dict | None:
    cleaned = "".join(ch for ch in code if ch.isdigit())
    if len(cleaned) < 8 or len(cleaned) > 14:
        return None
    try:
        response = httpx.get(
            _API.format(code=cleaned),
            headers={"User-Agent": "Ofertix/1.0 (product scan)"},
            timeout=8.0,
            follow_redirects=False,
        )
    except httpx.HTTPError:
        logger.warning("Open Food Facts lookup failed")
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if payload.get("status") != 1:
        return None
    product = payload.get("product") or {}
    name = str(product.get("product_name_es") or product.get("product_name") or product.get("product_name_en") or "").strip()
    if not name:
        return None
    image = str(product.get("image_front_url") or product.get("image_url") or "")
    brand = str(product.get("brands") or "").split(",")[0].strip()
    return {
        "id": f"off_{cleaned}",
        "name": name,
        "fullTitle": name,
        "brand": brand,
        "store": "Open Food Facts",
        "source": "open_food_facts",
        "image": image,
        "mainImage": image,
        "barcode": cleaned,
        "newPrice": 0,
        "currency": "",
        "affiliateUrl": f"https://world.openfoodfacts.org/product/{cleaned}",
        "status": "reference",
        "visibleToUsers": True,
        "priceNote": "Catalog match was not found. This is a public product record and has no store price.",
    }
