"""Export and delete the data Ofertix stores for one signed-in person."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from core.firebase import db

_OWNED = (
    ("price_alerts", "userId"),
    ("favorites", "userId"),
    ("watchlist", "userId"),
    ("notifications", "userId"),
    ("user_generated_deals", "creator_id"),
    ("coupons", "created_by"),
    ("user_blocks", "blockerId"),
)


def _require_db():
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _rows(database, collection: str, field: str, uid: str) -> list[dict[str, Any]]:
    try:
        docs = database.collection(collection).where(field, "==", uid).limit(500).stream()
    except Exception:
        return []
    rows = []
    for doc in docs:
        data = doc.to_dict() or {}
        data["id"] = doc.id
        rows.append(data)
    return rows


def export_account(uid: str) -> dict[str, Any]:
    database = _require_db()
    user_doc = database.collection("users").document(uid).get()
    profile = user_doc.to_dict() if user_doc.exists else {}
    for secret in ("fcmToken", "fcmTokens"):
        profile.pop(secret, None)
    payload: dict[str, Any] = {"uid": uid, "profile": profile}
    for collection, field in _OWNED:
        payload[collection] = _rows(database, collection, field, uid)
    return payload


def delete_account(uid: str) -> dict[str, Any]:
    database = _require_db()
    deleted = 0
    for collection, field in _OWNED:
        for row in _rows(database, collection, field, uid):
            database.collection(collection).document(row["id"]).delete()
            deleted += 1
    database.collection("users").document(uid).delete()
    deleted += 1
    return {"ok": True, "deleted": deleted}
