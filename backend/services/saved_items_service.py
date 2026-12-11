"""Favorites and watchlist owned by the API, not by the phone."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from core.firebase import db
from importers.impact_prices import impact_campaign_price_quarantined


def _require_db():
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _doc_id(uid: str, product_id: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in product_id)[:120]
    return f"{uid}_{safe}"


def _list(collection: str, uid: str) -> dict[str, Any]:
    database = _require_db()
    docs = database.collection(collection).where("userId", "==", uid).limit(200).stream()
    items = []
    for doc in docs:
        data = doc.to_dict() or {}
        if impact_campaign_price_quarantined(None, data.get("productId")):
            # Keep the favorite/watchlist entry and its remove action, not the
            # old price that was saved before the feed was quarantined.
            for field in ("newPrice", "oldPrice", "price", "currentPrice", "currency"):
                data[field] = None
        data["id"] = doc.id
        items.append(data)
    items.sort(key=lambda row: str(row.get("createdAt") or ""), reverse=True)
    return {"items": items, "count": len(items)}


def _save(collection: str, uid: str, product_id: str) -> dict[str, Any]:
    database = _require_db()
    product = database.collection("products").document(product_id).get()
    if not product.exists:
        raise HTTPException(status_code=404, detail="Product not found")
    raw = product.to_dict() or {}
    held = impact_campaign_price_quarantined(raw.get("campaignId"), product_id)
    doc_id = _doc_id(uid, product_id)
    payload = {
        "userId": uid,
        "productId": product_id,
        "name": raw.get("name") or raw.get("title") or product_id,
        "image": raw.get("image") or raw.get("mainImage") or "",
        "store": raw.get("store") or "",
        "newPrice": None if held else raw.get("newPrice") or raw.get("price"),
        "currency": None if held else raw.get("currency"),
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    database.collection(collection).document(doc_id).set(payload, merge=True)
    payload["id"] = doc_id
    return payload


def _remove(collection: str, uid: str, product_id: str) -> dict[str, Any]:
    database = _require_db()
    doc_id = _doc_id(uid, product_id)
    ref = database.collection(collection).document(doc_id)
    snap = ref.get()
    data = snap.to_dict() if snap.exists else None
    if not data or data.get("userId") != uid:
        raise HTTPException(status_code=404, detail="Saved item not found")
    ref.delete()
    return {"ok": True, "deleted": True, "id": doc_id}


def list_favorites(uid: str) -> dict[str, Any]:
    return _list("favorites", uid)


def save_favorite(uid: str, product_id: str) -> dict[str, Any]:
    return _save("favorites", uid, product_id)


def delete_favorite(uid: str, product_id: str) -> dict[str, Any]:
    return _remove("favorites", uid, product_id)


def list_watchlist(uid: str) -> dict[str, Any]:
    return _list("watchlist", uid)


def save_watchlist(uid: str, product_id: str) -> dict[str, Any]:
    return _save("watchlist", uid, product_id)


def delete_watchlist(uid: str, product_id: str) -> dict[str, Any]:
    return _remove("watchlist", uid, product_id)


def save_fcm_token(uid: str, token: str, platform: str) -> dict[str, Any]:
    database = _require_db()
    clean = token.strip()
    if len(clean) < 10 or len(clean) > 4096:
        raise HTTPException(status_code=400, detail="Invalid device token")
    database.collection("users").document(uid).set(
        {
            "fcmToken": clean,
            "fcmTokenUpdatedAt": datetime.now(timezone.utc).isoformat(),
            "platform": platform[:20],
        },
        merge=True,
    )
    return {"ok": True}
