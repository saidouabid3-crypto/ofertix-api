"""Turn a product photo into a catalog search.

A vision model reads the photo and returns a shopping query. That query is
ranked with the same public catalog pipeline as /api/products/search.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from typing import Any

from fastapi import HTTPException

from core.firebase import db
from core.market_config import SUPPORTED_MARKETS, normalize_market
from services.llm_transport import LLMTransportError, llm_transport
from services.public_catalog_policy import evaluate_public_product, load_catalog_config
from services.public_product_service import (
    is_usable_public_product,
    prepare_public_product,
)
from services.smart_search_service import rank_search_results

logger = logging.getLogger("ofertix.visual_search")

_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_ALLOWED_TYPES = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
}
_VISION_PROMPT = (
    "You identify one retail product in a shopper's photo. "
    'Reply with JSON only: {"name":"","brand":"","category":"","query":""}. '
    "query is a short shopping search (brand plus product name). "
    "Use empty strings when the photo does not show a product."
)


def vision_is_ready() -> bool:
    return llm_transport.vision_ready()


def validate_product_photo(content: bytes, content_type: str | None) -> str:
    """Return the canonical mime type or raise HTTP 400."""
    mime = _ALLOWED_TYPES.get((content_type or "").split(";", 1)[0].strip().lower())
    if mime is None:
        raise HTTPException(
            status_code=400,
            detail="Photo must be a JPEG, PNG, or WebP image",
        )
    if not content:
        raise HTTPException(status_code=400, detail="Photo file is empty")
    if len(content) > _MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Photo must be under 5 MB")
    detected = _sniff_mime(content)
    if detected != mime:
        raise HTTPException(status_code=400, detail="Photo contents do not match the file type")
    return mime


def _sniff_mime(content: bytes) -> str | None:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def parse_vision_payload(raw: str) -> dict[str, str]:
    text = (raw or "").strip()
    fenced = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if fenced:
        text = fenced.group(0)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Vision response was not JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Vision response was not an object")

    def _clean(key: str) -> str:
        value = parsed.get(key) or ""
        return re.sub(r"\s+", " ", str(value)).strip()[:120]

    brand = _clean("brand")
    name = _clean("name")
    category = _clean("category")
    query = _clean("query")
    if not query:
        query = " ".join(part for part in (brand, name) if part).strip()
    if category and category.lower() not in query.lower():
        query = f"{query} {category}".strip()
    return {
        "brand": brand,
        "name": name,
        "category": category,
        "query": query[:200],
    }


async def identify_product(content: bytes, mime_type: str) -> dict[str, str]:
    if not vision_is_ready():
        raise HTTPException(
            status_code=503,
            detail=(
                "Visual search is not configured. "
                "Set GEMINI_API_KEY or OPENAI_API_KEY to a vision-capable model."
            ),
        )
    encoded = base64.b64encode(content).decode("ascii")
    try:
        completion = await llm_transport.complete_vision_json(
            prompt=_VISION_PROMPT,
            image_base64=encoded,
            mime_type=mime_type,
        )
        identified = parse_vision_payload(completion.content)
    except (LLMTransportError, ValueError):
        logger.warning("Visual identification failed", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail="Visual search is busy right now. Please try again in a moment.",
        ) from None
    identified["provider"] = completion.provider
    return identified


async def match_catalog(*, query: str, country: str, limit: int) -> dict[str, Any]:
    """Rank public catalog products for a vision query. Empty query returns no products."""
    if db is None:
        raise HTTPException(status_code=503, detail="Catalog is temporarily unavailable")

    market = normalize_market(country)
    currency = SUPPORTED_MARKETS[market]["currency"]
    cleaned = query.strip()
    if not cleaned:
        return {
            "country": market,
            "currency": currency,
            "count": 0,
            "products": [],
        }

    from routes.products import _stream_products

    display_limit = max(1, min(limit, 40))
    read_limit = min(max(display_limit * 6, 120), 300)
    config, raw_docs = await asyncio.gather(
        asyncio.to_thread(load_catalog_config),
        asyncio.to_thread(_stream_products, read_limit),
    )
    candidates: list[dict] = []
    seen: set[str] = set()
    for raw in raw_docs:
        item = prepare_public_product(raw, market)
        if not is_usable_public_product(item, market):
            continue
        fingerprint = item.get("fingerprint") or f"{item.get('store')}|{item.get('name')}|{item.get('newPrice')}"
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        decision = evaluate_public_product(item, config)
        if not decision["visible"]:
            continue
        item["publicRankScore"] = decision["rankScore"]
        candidates.append(item)

    ranked = rank_search_results(candidates, query=cleaned, limit=display_limit)
    products = ranked["ranked_products"]
    return {
        "country": market,
        "currency": currency,
        "count": len(products),
        "products": products,
    }
