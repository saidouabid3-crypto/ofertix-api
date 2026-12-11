"""Find exact offers by barcode without presenting directory names as prices."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Request

from core.api_errors import localized_error_response
from core.firebase import db
from core.market_config import SUPPORTED_MARKETS, normalize_market
from schemas.scan_schema import ScanRequest, ScanResponse
from services.offer_comparison import canonical_gtin
from services.open_food_facts import lookup_barcode
from services.public_catalog_policy import evaluate_public_product, load_catalog_config
from services.public_product_service import (
    is_usable_public_product, prepare_public_product, sanitize_public_product,
)

logger = logging.getLogger("ofertix.scan")
router = APIRouter(prefix="/api/scan", tags=["Scan"])
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_GTIN_FIELDS = ("gtin", "barcode", "ean", "ean13", "upc", "EAN", "UPC")


def _gtin_fields_match(raw: dict[str, Any], gtin: str) -> bool:
    values = set()
    for key in _GTIN_FIELDS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            # Some legacy records store UPC/EAN as numbers without leading zeros.
            value = str(value).zfill(14)
        if isinstance(value, str) and value.strip():
            values.add(canonical_gtin(value.strip().translate(_DIGITS)))
    # An offer with competing identifiers/variants isn't an exact match.
    return values == {gtin}


def _query_values(gtin: str) -> list:
    significant = gtin.lstrip("0")
    widths = (8, 12, 13, 14)
    return [significant.zfill(n) for n in widths if len(significant) <= n] + [int(significant)]


def _lookup_rows(gtin: str) -> tuple[list[dict[str, Any]], bool]:
    collection = db.collection("products")
    values = _query_values(gtin)

    def lookup(field):
        try:
            docs = collection.where(field, "in", values).limit(16).stream(timeout=3.0)
            return [{**(doc.to_dict() or {}), "id": doc.id} for doc in docs]
        except Exception:
            logger.warning("Barcode catalog lookup unavailable for %s", field)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        groups = list(pool.map(lookup, _GTIN_FIELDS))
    rows = {row["id"]: row for group in groups if group for row in group}
    return list(rows.values()), all(group is not None for group in groups)


def _prodirect_scope(row: dict[str, Any], market: str) -> bool:
    if str(row.get("campaignId") or "") != "27940" and not str(row.get("id") or "").startswith("impact_27940_"):
        return True
    return (market == "es" and row.get("source") == "impact_api"
            and str(row.get("campaignId")) == "27940"
            and str(row.get("catalogId")) == "39300" and row.get("currency") == "EUR")


def _catalog_lookup(gtin: str, market: str) -> tuple[list[dict[str, Any]], bool]:
    if db is None:
        return [], False
    rows, available = _lookup_rows(gtin)
    config = load_catalog_config() if rows else {}
    hits = []
    for raw in rows:
        if not _gtin_fields_match(raw, gtin) or not _prodirect_scope(raw, market):
            continue
        if market in {"es", "us"} and str(raw.get("currency") or "").strip().upper() != SUPPORTED_MARKETS[market]["currency"]:
            continue
        item = prepare_public_product(raw, market)
        if not is_usable_public_product(item, market):
            continue
        decision = evaluate_public_product(item, config)
        if decision.get("visible", False):
            hits.append((decision.get("rankScore") or 0, sanitize_public_product(item)))
    hits.sort(key=lambda hit: hit[0], reverse=True)
    return [item for _, item in hits[:20]], available


@router.get("/health")
async def scan_health() -> dict[str, str]:
    return {"status": "ok", "service": "ofertix-scan"}


@router.post("/product", response_model=ScanResponse)
async def scan_product(request: ScanRequest, http_request: Request) -> Any:
    code = request.code.strip().translate(_DIGITS)
    gtin = canonical_gtin(code)
    if gtin is None:
        return localized_error_response(
            status_code=422, code="SCAN_INVALID_BARCODE", message_id="scan_failed",
        )
    market = normalize_market(request.countryCode)
    currency = SUPPORTED_MARKETS[market]["currency"]
    try:
        try:
            matches, available = await asyncio.to_thread(_catalog_lookup, gtin, market)
        except Exception:
            logger.warning("Barcode offer search could not finish")
            matches, available = [], False
        reference = await asyncio.to_thread(lookup_barcode, code) if not matches else None
        if not available and not matches and not reference:
            return localized_error_response(
                status_code=503, code="SCAN_CATALOG_UNAVAILABLE", message_id="scan_failed",
            )
        return ScanResponse(
            code=code, query=str(matches[0].get("name") or code) if matches else code,
            country=market, currency=currency, count=len(matches), products=matches,
            catalogAvailable=available, reference=reference,
        )
    except Exception:
        logger.exception("Scan lookup failed")
        return localized_error_response(
            status_code=500, code="SCAN_LOOKUP_FAILED", message_id="scan_failed",
        )
