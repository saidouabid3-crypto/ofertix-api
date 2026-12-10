"""Barcode / QR product scan endpoints.

The Flutter ``ScanService`` posts ``{code, countryCode}`` to
``/api/scan/product`` and expects ``{query, products: [...]}`` back, with each
product shaped like the ``/products`` payload (so ``Product.fromMap`` decodes it
directly). This route reuses the exact same Firestore retrieval and
normalization pipeline as ``routes/products.py`` to guarantee that alignment,
then matches the scanned code against exact product identifiers.

All failures return a localized error payload via ``core.api_errors`` so the
client can show a friendly message in the user's language.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Request

from core.api_errors import localized_error_response
from core.firebase import db
from core.market_config import SUPPORTED_MARKETS, normalize_market
from routes.products import _prepare_search_candidates
from schemas.scan_schema import ScanRequest, ScanResponse
from services.listing_snapshot import search_index
from services import staging_public_offers
from services.open_food_facts import lookup_barcode
from services.public_catalog_policy import load_catalog_config

logger = logging.getLogger("ofertix.scan")
router = APIRouter(prefix="/api/scan", tags=["Scan"])

_IDENTIFIERS = ("barcode", "ean", "ean13", "gtin", "upc", "sku", "mpn", "code", "id", "asin")
_INDEX_LOOKUP_FIELDS = ("barcode", "ean", "ean13", "gtin", "upc", "sku")
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def _clean(value: Any) -> str:
    return str(value).strip().lower().translate(_DIGITS)


def _numeric_gtin(value: str) -> bool:
    return value.isascii() and value.isdigit() and len(value) in {8, 12, 13, 14}


def _identifier_match(row: dict[str, Any], code: str) -> bool:
    for field in _IDENTIFIERS:
        raw = row.get(field)
        if raw is None:
            continue
        value = _clean(raw)
        if value == code or (
            field in _INDEX_LOOKUP_FIELDS
            and _numeric_gtin(code)
            and _numeric_gtin(value)
            and value.zfill(14) == code.zfill(14)
        ):
            return True
    return False


def _direct_identifier_rows(code: str) -> list[dict[str, Any]]:
    """Use bounded equality queries when the snapshot has not ingested a code."""
    values: list[str | int] = [code]
    if _numeric_gtin(code):
        significant = code.lstrip("0") or "0"
        values = list(dict.fromkeys([code, *(
            significant.zfill(width) for width in (8, 12, 13, 14)
            if len(significant) <= width
        ), int(significant)]))
    collection = db.collection("products")

    def get_for(field: str) -> list[dict[str, Any]]:
        try:
            docs = collection.where(field, "in", values).limit(12).stream(timeout=3.0)
            return [dict(doc.to_dict() or {}, id=doc.id) for doc in docs]
        except Exception:
            logger.warning("Catalog barcode field lookup unavailable: %s", field)
            return []

    with ThreadPoolExecutor(max_workers=6) as pool:
        return [row for group in pool.map(get_for, _INDEX_LOOKUP_FIELDS) for row in group]


def _catalog_matches(code: str, market: str) -> list[dict[str, Any]]:
    if db is None:
        return []
    raw = search_index(db) or []
    config = load_catalog_config()
    unique = {row.get("id") or id(row): row for row in raw if _identifier_match(row, code)}
    hits = _prepare_search_candidates(list(unique.values()), market, config) if unique else []
    if not hits:
        rows = _direct_identifier_rows(code)
        unique = {row.get("id") or id(row): row for row in rows if _identifier_match(row, code)}
        hits = _prepare_search_candidates(list(unique.values()), market, config) if unique else []
    return sorted(hits, key=lambda row: row.get("publicRankScore") or 0, reverse=True)[:20]


def _best_query(item: dict[str, Any]) -> str:
    brand = str(item.get("brand") or "").strip()
    name = str(item.get("name") or item.get("title") or item.get("fullTitle") or "").strip()
    query = f"{brand} {name}".strip()
    return query or name or brand


@router.get("/health")
async def scan_health() -> dict[str, str]:
    return {"status": "ok", "service": "ofertix-scan"}


@router.post("/product", response_model=ScanResponse)
async def scan_product(request: ScanRequest, http_request: Request) -> Any:
    code = _clean(request.code)
    if not code:
        return localized_error_response(status_code=422, code="SCAN_EMPTY_CODE", message_id="scan_failed")
    market = normalize_market(request.countryCode)
    currency = SUPPORTED_MARKETS.get(market, {}).get("currency", "EUR")

    try:
        catalog_available = db is not None
        matches = await asyncio.to_thread(_catalog_matches, code, market) if catalog_available else []
        if not catalog_available and staging_public_offers.enabled():
            rows = await asyncio.to_thread(staging_public_offers.rows_for_market, market)
            # Only authoritative standard barcode fields qualify here. The
            # public feed often has no GTIN, so product identity can still be
            # shown separately, never a lookalike merchant price.
            exact = [row for row in (rows or []) if any(
                _numeric_gtin(value := _clean(row[key]))
                and value.zfill(14) == code.zfill(14)
                for key in ("barcode", "ean", "ean13", "gtin", "upc")
                if _numeric_gtin(code) and row.get(key) is not None
            )]
            if exact:
                config = await asyncio.to_thread(load_catalog_config)
                matches = _prepare_search_candidates(exact, market, config)
                catalog_available = bool(matches)
        reference = None
        if not matches and _numeric_gtin(code):
            row = await asyncio.to_thread(lookup_barcode, code)
            if row:
                reference = {key: row[key] for key in ("name", "brand", "source", "sourceUrl") if key in row}
        # A public reference is useful during an outage, but never claim
        # we checked local offers (or found none) if we could not query them.
        if not catalog_available and reference is None:
            return localized_error_response(status_code=503, code="SCAN_CATALOG_UNAVAILABLE", message_id="scan_failed")
        return ScanResponse(
            code=code, query=_best_query(matches[0]) if matches else code,
            country=market, currency=currency, count=len(matches), products=matches,
            reference=reference, catalogAvailable=catalog_available,
        )
    except Exception:
        logger.exception("Scan lookup failed")
        return localized_error_response(status_code=500, code="SCAN_LOOKUP_FAILED", message_id="scan_failed")
