from __future__ import annotations

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile

from core.ai_rate_limit import enforce_ai_rate_limit
from core.firebase import db

from services.visual_search_service import (
    identify_product,
    match_catalog,
    validate_product_photo,
    vision_is_ready,
)

router = APIRouter(prefix="/api/visual-search", tags=["Visual search"])

_MAX_BYTES = 5 * 1024 * 1024


async def _read_limited(upload: UploadFile) -> bytes:
    total = 0
    chunks: list[bytes] = []
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_BYTES:
            raise HTTPException(status_code=400, detail="Photo must be under 5 MB")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("")
async def visual_search(
    request: Request,
    image: UploadFile = File(...),
    country: str = Form("es"),
    limit: int = Form(20),
    authorization: str | None = Header(default=None),
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
):
    """Identify a product photo and return matching public catalog products.

    Counts against the same daily AI limit as /api/ai. Returns 503 when no
    vision-capable provider key is configured, before the limit is consumed.
    """
    if db is None:
        raise HTTPException(status_code=503, detail="Catalog is temporarily unavailable")
    content = await _read_limited(image)
    mime = validate_product_photo(content, image.content_type)
    if not vision_is_ready():
        raise HTTPException(
            status_code=503,
            detail=(
                "Visual search is not configured. "
                "Set GEMINI_API_KEY or OPENAI_API_KEY to a vision-capable model."
            ),
        )

    await enforce_ai_rate_limit(request, authorization, x_device_id)
    identified = await identify_product(content, mime)
    found = await match_catalog(query=identified["query"], country=country, limit=limit)
    return {
        "query": identified["query"],
        "brand": identified["brand"],
        "name": identified["name"],
        "category": identified["category"],
        "country": found["country"],
        "currency": found["currency"],
        "count": found["count"],
        "products": found["products"],
    }
