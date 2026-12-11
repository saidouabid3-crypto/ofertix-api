from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from core.firebase import db
from core.image_validator import filter_valid_images
from services.price_history_collector_service import price_history_collector_service
from utils.product_standard import normalize_product

logger = logging.getLogger("ofertix.sync")

def _env_number(name: str, default: float, *, as_int: bool = False) -> float:
    raw = os.getenv(name, str(default))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; using %s", name, raw, default)
        value = default
    if value <= 0:
        return default
    return int(value) if as_int else value


BATCH_LIMIT = int(_env_number("SYNC_PRODUCT_BATCH_LIMIT", 250, as_int=True))


async def _verify_product_url(url: str) -> bool:
    if not url or not url.startswith("http"):
        return False
    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            response = await client.head(url)
            if response.status_code >= 400:
                response = await client.get(url)
            return response.status_code < 400
    except Exception:
        return False


async def _sync_single_product(doc_id: str, data: dict[str, Any]) -> dict[str, Any]:
    product_url = str(
        data.get("affiliateUrl")
        or data.get("productUrl")
        or data.get("url")
        or ""
    ).strip()

    alive = await _verify_product_url(product_url) if product_url else True

    update: dict[str, Any] = {
        "lastSyncedAt": datetime.now(timezone.utc).isoformat(),
    }

    if not alive:
        update["isExpired"] = True
        update["status"] = "expired"
        update["visibleToUsers"] = False
        return update

    update["isExpired"] = False

    images = await filter_valid_images(
        [
            data.get("mainImage"),
            data.get("image"),
            *(data.get("images") or []),
            *(data.get("imageUrls") or []),
        ]
    )
    if images:
        update["images"] = images
        update["mainImage"] = images[0]
        update["image"] = images[0]

    # Refresh/import own price writes. Unscoped legacy livePrice/scrapedPrice
    # must neither override the offer nor trigger a second price-drop notification.
    normalized = normalize_product({**data, **update}, fallback_country=str(data.get("countryCode") or "es"))
    update.update(
        {
            "category": normalized.get("category"),
            "categoryGroup": normalized.get("categoryGroup"),
            "images": normalized.get("images", images),
            "mainImage": normalized.get("mainImage"),
            "image": normalized.get("image"),
        }
    )
    return update


async def run_product_sync_batch() -> dict[str, int]:
    logger.info("Starting product sync batch (limit=%s)", BATCH_LIMIT)
    if db is None:
        logger.warning("Product sync skipped; Firebase is not configured")
        return {"updated": 0, "expired": 0, "failed": 0, "scanned": 0}

    try:
        docs = list(
            db.collection("products")
            .where("visibleToUsers", "==", True)
            .limit(BATCH_LIMIT)
            .stream()
        )
    except Exception:
        docs = list(db.collection("products").limit(BATCH_LIMIT).stream())

    updated = 0
    expired = 0
    failed = 0

    for doc in docs:
        data = doc.to_dict() or {}
        try:
            patch = await _sync_single_product(doc.id, data)
            doc.reference.update(patch)
            updated += 1
            if patch.get("isExpired"):
                expired += 1
            else:
                # Record price snapshot — errors here never affect the sync count.
                try:
                    price_history_collector_service.record(
                        product_id=doc.id,
                        data={**data, **patch},
                        reason="product_sync",
                    )
                except Exception as ph_exc:
                    logger.debug("Price history skipped for %s: %s", doc.id, ph_exc)
        except Exception as exc:
            failed += 1
            logger.warning("Sync failed for %s: %s", doc.id, exc)

    summary = {"updated": updated, "expired": expired, "failed": failed, "scanned": len(docs)}
    logger.info("Product sync finished: %s", summary)

    try:
        db.collection("system_jobs").document("product_sync").set(
            {
                "lastRunAt": datetime.now(timezone.utc).isoformat(),
                "summary": summary,
            },
            merge=True,
        )
    except Exception:
        pass

    return summary


def run_product_sync_batch_sync() -> dict[str, int]:
    return asyncio.run(run_product_sync_batch())
