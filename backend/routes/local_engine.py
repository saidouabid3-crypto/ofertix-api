from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from math import asin, cos, radians, sin, sqrt
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core.auth import require_active_user, require_admin

logger = logging.getLogger("ofertix.local")

router = APIRouter(tags=["ofertix-local"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    dlat = radians(lat2 - lat1)
    dlng = radians(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2
    return 2 * radius * asin(sqrt(a))


class LocalStorePayload(BaseModel):
    id: Optional[str] = Field(default=None, max_length=80)
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2000)
    logo: str = Field(default="", max_length=500)
    cover_image: str = Field(default="", max_length=500)
    category: str = Field(default="general", max_length=80)
    address: str = Field(default="", max_length=240)
    city: str = Field(default="", max_length=120)
    country_code: str = Field(default="es", max_length=8)
    latitude: float = Field(default=0, ge=-90, le=90)
    longitude: float = Field(default=0, ge=-180, le=180)
    phone: str = Field(default="", max_length=40)
    whatsapp: str = Field(default="", max_length=40)
    website: str = Field(default="", max_length=500)
    merchant_id: str = Field(default="", max_length=128)
    verified: bool = False
    featured: bool = False
    active: bool = True
    opening_hours: Dict[str, str] = Field(default_factory=dict)


class LocalOfferPayload(BaseModel):
    id: Optional[str] = Field(default=None, max_length=80)
    store_id: str = Field(default="", max_length=80)
    store_name: str = Field(default="", max_length=160)
    title: str = Field(min_length=1, max_length=180)
    description: str = Field(default="", max_length=2000)
    image: str = Field(default="", max_length=500)
    category: str = Field(default="general", max_length=80)
    old_price: float = Field(default=0, ge=0, le=1_000_000)
    new_price: float = Field(ge=0, le=1_000_000)
    currency: str = Field(default="EUR", min_length=3, max_length=3)
    discount_percent: int = Field(default=0, ge=0, le=100)
    city: str = Field(default="", max_length=120)
    country_code: str = Field(default="es", max_length=8)
    latitude: float = Field(default=0, ge=-90, le=90)
    longitude: float = Field(default=0, ge=-180, le=180)
    whatsapp: str = Field(default="", max_length=40)
    status: str = "pending"
    source: str = Field(default="merchant", max_length=40)
    starts_at: Optional[str] = Field(default=None, max_length=40)
    ends_at: Optional[str] = Field(default=None, max_length=40)


class _LocalRepository:
    def __init__(self) -> None:
        self._db = self._load_firestore()
        self._stores: Dict[str, Dict[str, Any]] = {}
        self._offers: Dict[str, Dict[str, Any]] = {}

    def _load_firestore(self):
        try:
            import firebase_admin
            from firebase_admin import firestore
            if not firebase_admin._apps:
                return None
            return firestore.client()
        except Exception:
            return None

    def _collection(self, name: str):
        if self._db is None:
            return None
        return self._db.collection(name)

    def list_stores(
        self,
        *,
        country: Optional[str] = "es",
        city: Optional[str] = None,
        featured: Optional[bool] = None,
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        country_code = (country or "").strip().lower() or None
        collection = self._collection("local_stores")
        if collection is not None:
            from services.ttl_cache import cached, owner_id

            key = f"local_stores:{owner_id(collection)}:{country_code}:{city}:{featured}:{limit}"
            return cached(key, lambda: self._load_stores(collection, country_code, city, featured, limit))
        values = [s for s in self._stores.values() if s.get("active", True)]
        return self._filter_places(values, country_code, city, featured)[:limit]

    def _load_stores(self, collection, country_code, city, featured, limit):
        from services.ttl_cache import is_quota_error

        if True:
            try:
                return self._query_stores(collection, country_code, city, featured, limit)
            except Exception as exc:
                if is_quota_error(exc):
                    raise
                logger.warning("local store query failed; filtering a smaller scan", exc_info=True)
                docs = collection.where("active", "==", True).limit(max(limit, 200)).stream()
                items = [self._with_id(doc.id, doc.to_dict()) for doc in docs]
                return self._filter_places(items, country_code, city, featured)[:limit]

    def _query_stores(self, collection, country_code, city, featured, limit):
        query = collection.where("active", "==", True)
        if country_code:
            query = query.where("country_code", "==", country_code)
        if city:
            query = query.where("city", "==", city)
        if featured is not None:
            query = query.where("featured", "==", featured)
        docs = query.limit(limit).stream()
        return [self._with_id(doc.id, doc.to_dict()) for doc in docs]

    @staticmethod
    def _filter_places(items, country_code, city, featured, *, status: Optional[str] = None):
        values = list(items)
        if country_code:
            values = [item for item in values if str(item.get("country_code") or "es").lower() == country_code]
        if city:
            values = [item for item in values if item.get("city") == city]
        if featured is not None:
            values = [item for item in values if bool(item.get("featured")) == featured]
        if status:
            values = [item for item in values if item.get("status") == status]
        return values

    def nearby_stores(
        self,
        *,
        lat: float,
        lng: float,
        radius_km: float,
        category: Optional[str],
        limit: int,
    ) -> List[Dict[str, Any]]:
        stores = self.list_stores(country=None, limit=500)
        ranked: List[Dict[str, Any]] = []
        for store in stores:
            store_lat = float(store.get("latitude") or 0)
            store_lng = float(store.get("longitude") or 0)
            if not store_lat or not store_lng:
                continue
            if category and store.get("category") != category:
                continue
            distance = _distance_km(lat, lng, store_lat, store_lng)
            if distance <= radius_km:
                ranked.append({**store, "distance_km": round(distance, 2)})
        ranked.sort(key=lambda item: item["distance_km"])
        return ranked[:limit]

    def get_store(self, store_id: str) -> Dict[str, Any]:
        collection = self._collection("local_stores")
        if collection is not None:
            doc = collection.document(store_id).get()
            if not doc.exists:
                raise HTTPException(status_code=404, detail="Store not found")
            return self._with_id(doc.id, doc.to_dict())
        if store_id not in self._stores:
            raise HTTPException(status_code=404, detail="Store not found")
        return self._stores[store_id]

    def _existing_record(self, collection_name: str, memory: Dict[str, Dict[str, Any]], doc_id: str) -> Optional[Dict[str, Any]]:
        if not doc_id:
            return None
        collection = self._collection(collection_name)
        if collection is not None:
            doc = collection.document(doc_id).get()
            if not doc.exists:
                return None
            return doc.to_dict() or {}
        return memory.get(doc_id)

    def save_store(self, payload: LocalStorePayload, merchant_id: str) -> Dict[str, Any]:
        store_id = (payload.id or "").strip() or f"store_{uuid4().hex[:16]}"
        existing = self._existing_record("local_stores", self._stores, store_id if payload.id else "")
        if existing is not None and str(existing.get("merchant_id") or "") != merchant_id:
            raise HTTPException(status_code=403, detail="You cannot edit this store")
        data = payload.model_dump(exclude={"id"})
        hours = data.get("opening_hours") or {}
        if not isinstance(hours, dict):
            hours = {}
        data.update({
            "id": store_id,
            "merchant_id": merchant_id,
            "country_code": str(data.get("country_code") or "es").lower()[:8],
            "opening_hours": {str(key)[:20]: str(value)[:40] for key, value in list(hours.items())[:14]},
            "verified": bool(existing.get("verified")) if existing else False,
            "featured": bool(existing.get("featured")) if existing else False,
            "moderationStatus": (existing or {}).get("moderationStatus") or "pending",
            "active": bool(existing.get("active")) if existing else False,
            "views": int(existing.get("views") or 0) if existing else 0,
            "offer_count": int(existing.get("offer_count") or 0) if existing else 0,
            "created_at": (existing or {}).get("created_at") or _now(),
            "updated_at": _now(),
        })
        collection = self._collection("local_stores")
        if collection is not None:
            collection.document(store_id).set(data, merge=existing is not None)
        self._stores[store_id] = data
        return data

    def list_offers(
        self,
        *,
        status: Optional[str] = "active",
        country: Optional[str] = "es",
        city: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        country_code = (country or "").strip().lower() or None
        collection = self._collection("local_offers")
        if collection is not None:
            try:
                query = collection
                if country_code:
                    query = query.where("country_code", "==", country_code)
                if status:
                    query = query.where("status", "==", status)
                if city:
                    query = query.where("city", "==", city)
                docs = query.limit(limit).stream()
                return [self._with_id(doc.id, doc.to_dict()) for doc in docs]
            except Exception:
                logger.warning("local offer query failed; filtering a smaller scan", exc_info=True)
                base = collection.where("status", "==", status).limit(max(limit, 200)) if status else collection.limit(max(limit, 200))
                docs = base.stream()
                items = [self._with_id(doc.id, doc.to_dict()) for doc in docs]
                return self._filter_places(items, country_code, city, None, status=status)[:limit]
        values = list(self._offers.values())
        return self._filter_places(values, country_code, city, None, status=status)[:limit]

    def nearby_offers(
        self,
        *,
        lat: float,
        lng: float,
        radius_km: float,
        category: Optional[str],
        limit: int,
    ) -> List[Dict[str, Any]]:
        offers = self.list_offers(status="active", country=None, limit=500)
        ranked: List[Dict[str, Any]] = []
        for offer in offers:
            offer_lat = float(offer.get("latitude") or 0)
            offer_lng = float(offer.get("longitude") or 0)
            if not offer_lat or not offer_lng:
                continue
            if category and offer.get("category") != category:
                continue
            distance = _distance_km(lat, lng, offer_lat, offer_lng)
            if distance <= radius_km:
                ranked.append({**offer, "distance_km": round(distance, 2)})
        ranked.sort(key=lambda item: item["distance_km"])
        return ranked[:limit]

    def store_offers(self, store_id: str) -> List[Dict[str, Any]]:
        collection = self._collection("local_offers")
        if collection is not None:
            docs = (
                collection
                .where("store_id", "==", store_id)
                .where("status", "==", "active")
                .limit(100)
                .stream()
            )
            return [self._with_id(doc.id, doc.to_dict()) for doc in docs]
        return [
            o for o in self._offers.values()
            if o.get("store_id") == store_id and o.get("status") == "active"
        ]

    def save_offer(self, payload: LocalOfferPayload, merchant_id: str) -> Dict[str, Any]:
        offer_id = (payload.id or "").strip() or f"offer_{uuid4().hex[:16]}"
        existing = self._existing_record("local_offers", self._offers, offer_id if payload.id else "")
        if existing is not None and str(existing.get("merchant_id") or "") != merchant_id:
            raise HTTPException(status_code=403, detail="You cannot edit this offer")
        data = payload.model_dump(exclude={"id"})
        discount = int(data.get("discount_percent") or 0)
        if discount <= 0 and data["old_price"] > data["new_price"] > 0:
            discount = round(((data["old_price"] - data["new_price"]) / data["old_price"]) * 100)
        data["discount_percent"] = max(0, min(discount, 100))
        data.update({
            "id": offer_id,
            "merchant_id": merchant_id,
            "country_code": str(data.get("country_code") or "es").lower()[:8],
            "status": "pending",
            "risk_level": self._risk_level(data),
            "risk_score": self._risk_score(data),
            "views": int(existing.get("views") or 0) if existing else 0,
            "clicks": int(existing.get("clicks") or 0) if existing else 0,
            "created_at": (existing or {}).get("created_at") or _now(),
            "updated_at": _now(),
        })
        collection = self._collection("local_offers")
        if collection is not None:
            collection.document(offer_id).set(data, merge=existing is not None)
        self._offers[offer_id] = data
        return data

    def update_offer_status(self, offer_id: str, status: str, reason: str = "") -> Dict[str, Any]:
        collection = self._collection("local_offers")
        patch = {
            "status": status,
            "review_reason": reason,
            "reviewed_at": _now(),
            "updated_at": _now(),
        }
        if collection is not None:
            doc = collection.document(offer_id).get()
            if not doc.exists:
                raise HTTPException(status_code=404, detail="Offer not found")
            collection.document(offer_id).set(patch, merge=True)
            return self._with_id(offer_id, {**doc.to_dict(), **patch})
        if offer_id not in self._offers:
            raise HTTPException(status_code=404, detail="Offer not found")
        self._offers[offer_id].update(patch)
        return self._offers[offer_id]

    def click_offer(self, offer_id: str) -> Dict[str, Any]:
        collection = self._collection("local_offers")
        if collection is not None:
            doc_ref = collection.document(offer_id)
            doc = doc_ref.get()
            if not doc.exists:
                raise HTTPException(status_code=404, detail="Offer not found")
            data = self._with_id(offer_id, doc.to_dict())
            if str(data.get("status") or "") != "active":
                raise HTTPException(status_code=404, detail="Offer not found")
            data["clicks"] = int(data.get("clicks") or 0) + 1
            doc_ref.set({"clicks": data["clicks"], "updated_at": _now()}, merge=True)
            return data
        if offer_id not in self._offers or str(self._offers[offer_id].get("status") or "") != "active":
            raise HTTPException(status_code=404, detail="Offer not found")
        self._offers[offer_id]["clicks"] = int(self._offers[offer_id].get("clicks") or 0) + 1
        return self._offers[offer_id]

    def _risk_score(self, data: Dict[str, Any]) -> int:
        score = 0
        if not data.get("image"):
            score += 15
        if not data.get("store_name"):
            score += 20
        if float(data.get("new_price") or 0) <= 0:
            score += 30
        if int(data.get("discount_percent") or 0) >= 70:
            score += 20
        if not data.get("latitude") or not data.get("longitude"):
            score += 10
        return min(score, 100)

    def _risk_level(self, data: Dict[str, Any]) -> str:
        score = self._risk_score(data)
        if score >= 60:
            return "RED"
        if score >= 30:
            return "YELLOW"
        return "GREEN"

    def _with_id(self, doc_id: str, data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        payload = dict(data or {})
        payload.setdefault("id", doc_id)
        return payload


repo = _LocalRepository()


def _required_uid(current_user: dict) -> str:
    uid = str(current_user.get("uid") or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    return uid


# ---------------------------------------------------------------------------
# Public store endpoints
# ---------------------------------------------------------------------------

@router.get("/api/local/stores")
async def list_local_stores(
    country: str = "es",
    city: Optional[str] = None,
    featured: Optional[bool] = None,
    limit: int = Query(30, ge=1, le=100),
):
    items = await asyncio.to_thread(
        repo.list_stores, country=country, city=city, featured=featured, limit=limit
    )
    return {"items": items}


@router.get("/api/local/stores/nearby")
async def nearby_local_stores(
    lat: float,
    lng: float,
    radiusKm: float = Query(10, ge=1, le=100),
    category: Optional[str] = None,
    limit: int = Query(30, ge=1, le=100),
):
    items = await asyncio.to_thread(
        repo.nearby_stores, lat=lat, lng=lng, radius_km=radiusKm, category=category, limit=limit
    )
    return {"items": items}


@router.get("/api/local/stores/{store_id}")
async def get_local_store(store_id: str):
    store = await asyncio.to_thread(repo.get_store, store_id)
    return {"store": store}


@router.get("/api/local/stores/{store_id}/offers")
async def get_local_store_offers(store_id: str):
    items = await asyncio.to_thread(repo.store_offers, store_id)
    return {"items": items}


@router.get("/api/local/offers/nearby")
async def nearby_local_offers(
    lat: float,
    lng: float,
    radiusKm: float = Query(10, ge=1, le=100),
    category: Optional[str] = None,
    limit: int = Query(50, ge=1, le=100),
):
    items = await asyncio.to_thread(
        repo.nearby_offers, lat=lat, lng=lng, radius_km=radiusKm, category=category, limit=limit
    )
    return {"items": items}


@router.get("/api/local/offers/hot")
async def hot_local_offers(
    country: str = "es",
    city: Optional[str] = None,
    limit: int = Query(30, ge=1, le=100),
):
    items = await asyncio.to_thread(
        repo.list_offers, status="active", country=country, city=city, limit=limit
    )
    items.sort(
        key=lambda item: (int(item.get("clicks") or 0), int(item.get("discount_percent") or 0)),
        reverse=True,
    )
    return {"items": items[:limit]}


@router.post("/api/local/offers/{offer_id}/click")
async def click_local_offer(offer_id: str):
    offer = await asyncio.to_thread(repo.click_offer, offer_id)
    return {"offer": offer}


# ---------------------------------------------------------------------------
# Merchant endpoints — identity verified from Firebase JWT
# ---------------------------------------------------------------------------

@router.get("/api/merchant/stores")
async def merchant_stores(current_user: dict = Depends(require_active_user)):
    merchant = _required_uid(current_user)
    all_stores = await asyncio.to_thread(repo.list_stores, country=None, limit=100)
    return {"items": [s for s in all_stores if s.get("merchant_id") == merchant]}


@router.post("/api/merchant/stores")
async def create_merchant_store(
    payload: LocalStorePayload,
    current_user: dict = Depends(require_active_user),
):
    merchant = _required_uid(current_user)
    store = await asyncio.to_thread(repo.save_store, payload, merchant)
    return {"store": store}


@router.get("/api/merchant/offers")
async def merchant_offers(current_user: dict = Depends(require_active_user)):
    merchant = _required_uid(current_user)
    all_offers = await asyncio.to_thread(repo.list_offers, status=None, country=None, limit=100)
    return {"items": [o for o in all_offers if o.get("merchant_id") == merchant]}


@router.post("/api/merchant/offers")
async def create_merchant_offer(
    payload: LocalOfferPayload,
    current_user: dict = Depends(require_active_user),
):
    payload.status = "pending"
    merchant = _required_uid(current_user)
    offer = await asyncio.to_thread(repo.save_offer, payload, merchant)
    return {"offer": offer}


# ---------------------------------------------------------------------------
# Admin endpoints — require verified admin role
# ---------------------------------------------------------------------------

@router.get("/api/admin/local/offers/pending")
async def admin_pending_local_offers(
    limit: int = Query(50, ge=1, le=100),
    _: dict = Depends(require_admin),
):
    items = await asyncio.to_thread(repo.list_offers, status="pending", limit=limit)
    return {"items": items}


@router.post("/api/admin/local/offers/{offer_id}/approve")
async def admin_approve_local_offer(
    offer_id: str,
    _: dict = Depends(require_admin),
):
    offer = await asyncio.to_thread(repo.update_offer_status, offer_id, "active")
    return {"offer": offer}


@router.post("/api/admin/local/offers/{offer_id}/reject")
async def admin_reject_local_offer(
    offer_id: str,
    payload: Dict[str, Any] | None = None,
    _: dict = Depends(require_admin),
):
    reason = str((payload or {}).get("reason") or "Rejected by admin")
    offer = await asyncio.to_thread(repo.update_offer_status, offer_id, "rejected", reason)
    return {"offer": offer}
