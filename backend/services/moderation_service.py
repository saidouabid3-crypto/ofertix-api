"""One review list for coupons, local stores, and user-submitted deals."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from core.firebase import db

_QUEUES = {"coupons", "stores", "user-deals"}


def _require_db():
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_queue(queue: str, limit: int = 50) -> dict[str, Any]:
    if queue not in _QUEUES:
        raise HTTPException(status_code=400, detail="Unknown review queue")
    database = _require_db()
    safe_limit = max(1, min(limit, 100))
    if queue == "coupons":
        docs = database.collection("coupons").where("status", "==", "pending").limit(safe_limit).stream()
        items = [{"id": doc.id, **(doc.to_dict() or {})} for doc in docs]
    elif queue == "stores":
        docs = database.collection("local_stores").where("moderationStatus", "==", "pending").limit(safe_limit).stream()
        items = [{"id": doc.id, **(doc.to_dict() or {})} for doc in docs]
    else:
        docs = database.collection("user_generated_deals").where("status", "==", "pending").limit(safe_limit).stream()
        items = [{"id": doc.id, **(doc.to_dict() or {})} for doc in docs]
    return {"queue": queue, "items": items, "count": len(items)}


def review(queue: str, item_id: str, action: str, reviewer: str) -> dict[str, Any]:
    if queue not in _QUEUES:
        raise HTTPException(status_code=400, detail="Unknown review queue")
    if action not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="Action must be approve or reject")
    database = _require_db()
    collection = {
        "coupons": "coupons",
        "stores": "local_stores",
        "user-deals": "user_generated_deals",
    }[queue]
    ref = database.collection(collection).document(item_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Item not found")
    if queue == "stores":
        patch = {
            "moderationStatus": "approved" if action == "approve" else "rejected",
            "active": action == "approve",
            "reviewedAt": _now(),
            "reviewedBy": reviewer,
        }
    else:
        patch = {
            "status": "active" if queue == "coupons" and action == "approve" else (
                "approved" if action == "approve" else "rejected"
            ),
            "reviewedAt": _now(),
            "reviewedBy": reviewer,
        }
        if queue == "coupons" and action == "reject":
            patch["status"] = "rejected"
    ref.set(patch, merge=True)
    data = snap.to_dict() or {}
    data.update(patch)
    data["id"] = item_id
    return {"queue": queue, "item": data}
