from __future__ import annotations

import asyncio
import hmac
import logging
import os
from typing import Any

from fastapi import Query, APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field

from services.price_alert_checker_service import price_alert_checker_service

logger = logging.getLogger("ofertix.routes.jobs")

router = APIRouter(prefix="/api/jobs", tags=["Jobs"])

_JOB_SECRET_ENV = "JOB_SECRET"

# Render Cron setup:
# - Env var required on Render: JOB_SECRET=<strong-random-secret>
# - Method/URL: POST https://ofertix-api.onrender.com/api/jobs/check-price-alerts
# - Header: X-Job-Secret: <JOB_SECRET>
# - Recommended schedule before launch: every 6 hours.


def _verify_secret(provided: str | None) -> None:
    """Reject the request if JOB_SECRET is not configured or does not match."""
    expected = os.getenv(_JOB_SECRET_ENV, "").strip()
    if not expected:
        logger.error("JOB_SECRET is not set; refusing %s", _JOB_SECRET_ENV)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Job endpoint is not configured",
        )
    provided_bytes = (provided or "").encode("utf-8")
    expected_bytes = expected.encode("utf-8")
    if not hmac.compare_digest(provided_bytes, expected_bytes):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Job-Secret header.",
        )


@router.post("/check-price-alerts")
async def check_price_alerts(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    """
    Manually triggers the price alert checker.

    Protected: requires X-Job-Secret header matching the JOB_SECRET env var.

    Designed to be called by:
    - Render Cron Jobs (scheduled external HTTP trigger)
    - Admin scripts
    - Manual curl for testing

    Example:
        curl -X POST https://your-api.onrender.com/api/jobs/check-price-alerts \\
             -H "X-Job-Secret: your-secret"

    Response: {checked, triggered, skipped, errors, push}
    push.provider is "onesignal" or "record_only".
    """
    _verify_secret(x_job_secret)
    logger.info("Manual price alert check triggered via API")
    try:
        result = await price_alert_checker_service.run()
        return result
    except Exception as exc:
        logger.exception("Price alert check job failed: %s", exc)
        raise HTTPException(status_code=500, detail="Price alert check failed")


def _run_backfill(limit: int) -> dict[str, Any]:
    """Synchronous backfill runner — called in a thread from the async handler."""
    from core.firebase import db
    from services.price_history_collector_service import price_history_collector_service

    try:
        docs = list(db.collection("products").limit(limit).stream())
    except Exception as exc:
        logger.warning("Backfill could not read products: %s", type(exc).__name__)
        return {"error": "Backfill could not read products", "checked": 0, "recorded": 0, "skipped": 0, "errors": 1}

    checked = recorded = skipped = errors = 0
    for doc in docs:
        checked += 1
        try:
            result = price_history_collector_service.record(
                product_id=doc.id,
                data=doc.to_dict() or {},
                reason="job_backfill",
            )
            if result["recorded"]:
                recorded += 1
            else:
                skipped += 1
        except Exception as exc:
            errors += 1
            logger.warning("Backfill error for %s: %s", doc.id, exc)

    return {"checked": checked, "recorded": recorded, "skipped": skipped, "errors": errors}


@router.post("/backfill-price-history")
async def backfill_price_history(
    limit: int = 200,
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    """
    Backfill one price_history point per product with a valid price.

    Safe to re-run — dedupe prevents duplicate writes for the same product/price/day.
    Protected: requires X-Job-Secret header matching JOB_SECRET env var.

    Query params:
        limit: max products to process (default 200, max 1000)

    Example:
        curl -X POST https://your-api.onrender.com/api/jobs/backfill-price-history?limit=200 \\
             -H "X-Job-Secret: your-secret"

    Response: {checked, recorded, skipped, errors}
    """
    _verify_secret(x_job_secret)
    safe_limit = max(1, min(limit, 1000))
    logger.info("Backfill price history triggered via API (limit=%d)", safe_limit)
    try:
        result = await asyncio.to_thread(_run_backfill, safe_limit)
        return result
    except Exception as exc:
        logger.exception("Backfill price history job failed: %s", exc)
        raise HTTPException(status_code=500, detail="Price history backfill failed")


@router.post("/refresh-prices")
async def refresh_prices(
    limit: int = 50,
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    _verify_secret(x_job_secret)
    from services.price_refresh_service import refresh_batch

    return await asyncio.to_thread(refresh_batch, max(1, min(limit, 200)))


@router.post("/import-catalog")
async def import_catalog(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    _verify_secret(x_job_secret)
    from importers.impact import import_impact

    result = await asyncio.to_thread(import_impact)
    return result if isinstance(result, dict) else {"ok": True}


@router.post("/backup-firestore")
async def backup_firestore(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    _verify_secret(x_job_secret)
    from services.backup_service import run_backup

    return await asyncio.to_thread(run_backup)


class CatalogPurgeRequest(BaseModel):
    confirm: str = Field(min_length=1, max_length=80)


def _purge_client():
    from core.firebase import db

    if db is None:
        raise HTTPException(status_code=503, detail="Catalog purge is not configured")
    return db


@router.get("/purge-catalog/status")
async def purge_catalog_status(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    """Return jobs_status/catalog_purge. Requires X-Job-Secret."""
    _verify_secret(x_job_secret)
    from scripts.purge_catalog import read_purge_status

    client = _purge_client()
    return await asyncio.to_thread(read_purge_status, client)


@router.post("/purge-catalog")
async def purge_catalog(
    body: CatalogPurgeRequest,
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    """
    Start a background delete of products and marketplace_items.

    Requires X-Job-Secret and {"confirm":"DELETE-ALL-PRODUCTS"}.
    Returns as soon as the run is claimed. Poll GET /api/jobs/purge-catalog/status.
    No backup is written.
    """
    _verify_secret(x_job_secret)
    from scripts.purge_catalog import CONFIRM_PHRASE, PurgeError, begin_catalog_purge

    if body.confirm != CONFIRM_PHRASE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirmation phrase does not match",
        )

    client = _purge_client()

    def _start() -> dict:
        try:
            return begin_catalog_purge(client)
        except PurgeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    return await asyncio.to_thread(_start)


@router.get("/import-impact/status")
async def import_impact_status(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    """Return jobs_status/impact_import. Requires X-Job-Secret."""
    _verify_secret(x_job_secret)
    from core.firebase import db
    from importers.impact_api import read_impact_status

    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Firestore is not configured for Impact import.",
        )
    return await asyncio.to_thread(read_impact_status, db)


@router.post("/import-impact")
async def import_impact_catalog(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
) -> dict:
    """
    Start an Impact Partner API catalog import on a background thread.

    Requires X-Job-Secret. Returns as soon as the run is claimed.
    Poll GET /api/jobs/import-impact/status.
    Returns 409 when a run is already in progress, and 503 when the
    IMPACT_ACCOUNT_SID or IMPACT_AUTH_TOKEN configuration is missing.
    """
    _verify_secret(x_job_secret)
    from importers.impact_api import (
        ImpactConfigError,
        ImpactImportBusy,
        ImpactNotReady,
        begin_impact_import,
    )

    def _start() -> dict:
        try:
            return begin_impact_import()
        except ImpactImportBusy as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except (ImpactConfigError, ImpactNotReady) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc

    return await asyncio.to_thread(_start)


@router.post("/recategorize-products")
async def recategorize_products(
    x_job_secret: str | None = Header(default=None, alias="X-Job-Secret"),
    limit: int = Query(500, ge=1, le=2000),
    start_after: str | None = Query(None, alias="startAfter", max_length=300),
) -> dict:
    """Rewrite product categories from merchant category fields.

    Requires X-Job-Secret. Updates category fields only, and only on docs
    whose category actually changes. Reads at most `limit` docs per call;
    pass the returned `nextCursor` as `startAfter` to continue. Does not
    delete documents and does not change visibility.
    """
    _verify_secret(x_job_secret)
    from core.firebase import db
    from services.catalog_recategorize import apply_recategorize, paged_product_docs

    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Firestore is not configured",
        )

    def _run() -> dict:
        docs, state = paged_product_docs(db, limit=limit, start_after=start_after)
        report = apply_recategorize(docs, apply=True, batch_factory=db.batch)
        report["nextCursor"] = None if state["exhausted"] else state["last_id"]
        report["done"] = bool(state["exhausted"])
        if report.get("updated"):
            from services.catalog_snapshot import invalidate

            invalidate()
            from services.listing_snapshot import schedule_rebuild

            schedule_rebuild(db)
        return report

    return await asyncio.to_thread(_run)
