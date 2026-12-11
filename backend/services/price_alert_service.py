"""Signed-in price alerts stored in the same Firestore collection the checker reads."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from importers.impact_prices import (
    impact_campaign_price_quarantined,
    impact_offer_currency,
    impact_offer_exclusion_reason,
    unavailable_stock,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_db():
    from core.firebase import db

    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _price(data: dict[str, Any]) -> float | None:
    for key in ("newPrice", "price", "currentPrice", "sale_price"):
        try:
            value = float(data.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def _public_alert(alert_id: str, data: dict[str, Any]) -> dict[str, Any]:
    target = data.get("targetPrice")
    try:
        target_price = float(target) if target is not None else None
    except (TypeError, ValueError):
        target_price = None
    if target_price is not None and target_price <= 0:
        target_price = None
    held = impact_campaign_price_quarantined(None, data.get("productId"))
    return {
        "id": alert_id,
        "userId": str(data.get("userId") or ""),
        "productId": str(data.get("productId") or ""),
        "productName": str(data.get("productName") or data.get("name") or ""),
        "productImage": str(data.get("productImage") or data.get("image") or ""),
        "store": str(data.get("store") or ""),
        "currentPrice": None if held else _price(data),
        "baselinePrice": None if held else (_price({"newPrice": data.get("baselinePrice")}) or _price(data)),
        "targetPrice": target_price,
        "currency": str(data.get("currency") or "EUR"),
        "countryCode": str(data.get("countryCode") or data.get("country") or ""),
        "active": not held and data.get("active") is not False,
        "triggered": data.get("triggered") is True,
        "source": str(data.get("source") or "api"),
        "createdAt": data.get("createdAt"),
        "updatedAt": data.get("updatedAt"),
    }


class PriceAlertService:
    def create(self, *, user: dict, product_id: str, target_price: float | None, currency: str, country_code: str) -> dict[str, Any]:
        database = _require_db()
        uid = str(user.get("uid") or "").strip()
        if not uid:
            raise HTTPException(status_code=401, detail="Authentication required")
        product_id = product_id.strip()
        product = database.collection("products").document(product_id).get()
        if not product.exists:
            raise HTTPException(status_code=404, detail="Product not found")
        raw = {**(product.to_dict() or {}), "id": product_id}
        market = (country_code or "es").strip().lower()
        if (unavailable_stock(raw.get("stockAvailability"))
                or impact_campaign_price_quarantined(raw.get("campaignId"), product_id)
                or impact_offer_exclusion_reason(raw, market)):
            raise HTTPException(status_code=422, detail="This product does not have a verified price to watch")
        source_currency = impact_offer_currency(raw) if raw.get("source") in {"impact_api", "impact"} else None
        if source_currency and currency and currency.strip().upper() != source_currency:
            raise HTTPException(status_code=422, detail="Alert currency must match the merchant offer")
        current = _price(raw)
        if current is None:
            raise HTTPException(status_code=422, detail="This product has no price to watch")

        name = str(raw.get("name") or raw.get("title") or raw.get("fullTitle") or product_id).strip()[:200]
        image = str(raw.get("image") or raw.get("mainImage") or "")[:700]
        store = str(raw.get("store") or raw.get("source") or "")[:80]
        now = _now()
        existing = self._active_for_product(database, uid, product_id)
        payload = {
            "userId": uid,
            "productId": product_id,
            "productName": name,
            "productImage": image,
            "name": name,
            "image": image,
            "store": store,
            "currentPrice": current,
            "newPrice": current,
            "baselinePrice": current if existing is None else existing.to_dict().get("baselinePrice") or current,
            "targetPrice": target_price,
            "currency": (source_currency or currency or str(raw.get("currency") or "EUR")).upper()[:3],
            "countryCode": (country_code or "es").lower()[:8],
            "active": True,
            "triggered": False,
            "source": "api",
            "updatedAt": now,
        }
        if existing is None:
            alert_id = f"alert_{uuid4().hex[:16]}"
            payload["createdAt"] = now
            database.collection("price_alerts").document(alert_id).set(payload)
            created = True
        else:
            alert_id = existing.id
            payload["createdAt"] = (existing.to_dict() or {}).get("createdAt") or now
            existing.reference.set(payload, merge=True)
            created = False
        stored = database.collection("price_alerts").document(alert_id).get().to_dict() or payload
        return {"created": created, "alert": _public_alert(alert_id, stored)}

    def list_for_user(self, *, user: dict, limit: int = 50) -> dict[str, Any]:
        database = _require_db()
        uid = str(user.get("uid") or "").strip()
        safe_limit = max(1, min(limit, 100))
        docs = list(
            database.collection("price_alerts").where("userId", "==", uid).limit(200).stream()
        )
        items = [_public_alert(doc.id, doc.to_dict() or {}) for doc in docs]
        items.sort(key=lambda item: str(item.get("createdAt") or ""), reverse=True)
        page = items[:safe_limit]
        return {"items": page, "count": len(page)}

    def delete(self, *, user: dict, alert_id: str) -> dict[str, Any]:
        database = _require_db()
        uid = str(user.get("uid") or "").strip()
        alert_id = alert_id.strip()
        if not alert_id:
            raise HTTPException(status_code=404, detail="Price alert not found")
        ref = database.collection("price_alerts").document(alert_id)
        snap = ref.get()
        data = snap.to_dict() if snap.exists else None
        if not data or str(data.get("userId") or "") != uid:
            raise HTTPException(status_code=404, detail="Price alert not found")
        ref.delete()
        return {"ok": True, "deleted": True, "id": alert_id}

    @staticmethod
    def _active_for_product(database, uid: str, product_id: str):
        docs = database.collection("price_alerts").where("userId", "==", uid).limit(200).stream()
        for doc in docs:
            data = doc.to_dict() or {}
            if str(data.get("productId") or "") == product_id and data.get("active") is not False and data.get("triggered") is not True:
                return doc
        return None


price_alert_service = PriceAlertService()
