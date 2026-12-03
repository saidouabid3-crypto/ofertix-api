"""Copy a bounded snapshot of Firestore into Cloud Storage. No bucket means no backup."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from core.firebase import db

logger = logging.getLogger("ofertix.backup")

_COLLECTIONS = ("products", "users", "price_alerts", "coupons", "marketplace_items")


def run_backup(limit_per_collection: int = 500) -> dict[str, Any]:
    bucket_name = os.getenv("BACKUP_GCS_BUCKET", "").strip()
    if not bucket_name:
        raise HTTPException(
            status_code=503,
            detail="Firestore backup is not configured. Set BACKUP_GCS_BUCKET.",
        )
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    snapshot: dict[str, list[dict[str, Any]]] = {}
    for name in _COLLECTIONS:
        rows = []
        try:
            docs = db.collection(name).limit(max(1, min(limit_per_collection, 2000))).stream()
            for doc in docs:
                row = doc.to_dict() or {}
                row["id"] = doc.id
                rows.append(row)
        except Exception:
            logger.warning("Backup skipped collection %s", name)
        snapshot[name] = rows
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    blob_name = f"ofertix-backups/{stamp}.json"
    payload = json.dumps(snapshot, default=str).encode("utf-8")
    try:
        from google.cloud import storage

        client = storage.Client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        blob.upload_from_string(payload, content_type="application/json")
    except Exception as exc:
        logger.error("Backup upload failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Firestore backup could not be uploaded") from exc
    return {
        "ok": True,
        "bucket": bucket_name,
        "object": blob_name,
        "collections": {name: len(rows) for name, rows in snapshot.items()},
    }
