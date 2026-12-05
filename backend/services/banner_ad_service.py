"""Admin-owned banner documents in the ads collection."""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import HTTPException

from core.firebase import db

_PLACEMENT = re.compile(r"^[a-z0-9_]{1,40}$")
_TYPES = {"banner", "sponsored_product", "video"}
_BLOCKED_HOSTS = {"localhost", "metadata", "metadata.google.internal", "metadata.google"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_time(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _public_link(url: str, *, label: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=422, detail=f"{label} must be an http(s) URL")
    host = parsed.hostname.lower().rstrip(".")
    if host in _BLOCKED_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        raise HTTPException(status_code=422, detail=f"{label} must be a public URL")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
    ):
        raise HTTPException(status_code=422, detail=f"{label} must be a public URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{label} has an invalid port") from exc
    if port not in {None, 80, 443}:
        raise HTTPException(status_code=422, detail=f"{label} must use port 80 or 443")
    return parsed.geturl()


def _optional_link(value: Any, *, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return _public_link(text, label=label)


def prepare_banner(data: dict, *, creating: bool, existing: Optional[dict] = None) -> dict:
    """Validate a create or partial update and return the stored document fields."""
    source = existing.copy() if existing else {}
    incoming = data or {}

    def pick(key: str, default: Any = None) -> Any:
        if key in incoming and incoming[key] is not None:
            return incoming[key]
        if key in source:
            return source[key]
        return default

    title = str(pick("title", "") or "").strip()
    if not title or len(title) > 120:
        raise HTTPException(status_code=422, detail="Title must be 1-120 characters")

    description = str(pick("description", "") or "").strip()
    if len(description) > 500:
        raise HTTPException(status_code=422, detail="Description must be 500 characters or less")

    placement = str(pick("placement", "home_top") or "home_top").strip().lower()
    if not _PLACEMENT.match(placement):
        raise HTTPException(status_code=422, detail="Placement must be a short lowercase id")

    ad_type = str(pick("type", "banner") or "banner").strip().lower()
    if ad_type not in _TYPES:
        raise HTTPException(status_code=422, detail="Type must be banner, sponsored_product, or video")

    tracking = pick("trackingUrl", None)
    if tracking is None:
        tracking = pick("trackingLink", None)
    if tracking is None:
        tracking = pick("landingPage", "")
    tracking_url = _public_link(str(tracking or ""), label="Tracking URL")

    media_url = _optional_link(pick("mediaUrl", ""), label="Media URL")
    thumbnail_url = _optional_link(pick("thumbnailUrl", ""), label="Thumbnail URL")
    impression_url = _optional_link(pick("impressionUrl", ""), label="Impression URL")
    if ad_type == "video" and not media_url:
        raise HTTPException(status_code=422, detail="Video ads require a media URL")

    country = str(pick("countryCode", "global") or "global").strip().lower()
    if not re.fullmatch(r"[a-z0-9]{2,10}", country):
        raise HTTPException(status_code=422, detail="countryCode must be 2-10 letters or digits")

    try:
        priority = int(pick("priority", 10))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Priority must be an integer") from exc
    if priority < 0 or priority > 9999:
        raise HTTPException(status_code=422, detail="Priority must be between 0 and 9999")

    active_raw = pick("isActive", True)
    if not isinstance(active_raw, bool):
        raise HTTPException(status_code=422, detail="isActive must be true or false")

    try:
        if "startAt" in incoming:
            start_at = _parse_time(incoming.get("startAt"))
        else:
            start_at = _parse_time(source.get("startAt"))
        if "endAt" in incoming:
            end_at = _parse_time(incoming.get("endAt"))
        else:
            end_at = _parse_time(source.get("endAt"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="startAt and endAt must be ISO timestamps") from exc
    if start_at and end_at and end_at <= start_at:
        raise HTTPException(status_code=422, detail="endAt must be after startAt")

    def count(key: str) -> int:
        try:
            value = int(pick(key, 0) or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"{key} must be an integer") from exc
        if value < 0:
            raise HTTPException(status_code=422, detail=f"{key} cannot be negative")
        return value

    creative = str(pick("creativeName", "") or "").strip()
    if len(creative) > 120:
        raise HTTPException(status_code=422, detail="creativeName must be 120 characters or less")

    def dimension(key: str) -> Optional[int]:
        raw = pick(key, None)
        if raw is None or raw == "":
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"{key} must be an integer") from exc
        if value < 1 or value > 4000:
            raise HTTPException(status_code=422, detail=f"{key} must be between 1 and 4000")
        return value

    now = _iso(_utcnow())
    stored = {
        "title": title,
        "description": description,
        "placement": placement,
        "type": ad_type,
        "trackingUrl": tracking_url,
        "trackingLink": tracking_url,
        "landingPage": tracking_url,
        "mediaUrl": media_url,
        "thumbnailUrl": thumbnail_url,
        "impressionUrl": impression_url,
        "countryCode": country,
        "priority": priority,
        "isActive": active_raw,
        "clicks": count("clicks") if creating or "clicks" in incoming else int(source.get("clicks") or 0),
        "impressions": count("impressions") if creating or "impressions" in incoming else int(source.get("impressions") or 0),
        "creativeName": creative,
        "width": dimension("width"),
        "height": dimension("height"),
        "startAt": _iso(start_at) if start_at else None,
        "endAt": _iso(end_at) if end_at else None,
        "updatedAt": now,
    }
    if creating:
        stored["createdAt"] = now
        stored["clicks"] = count("clicks")
        stored["impressions"] = count("impressions")
    else:
        stored["createdAt"] = source.get("createdAt") or now
    return stored


def is_live_banner(
    data: dict,
    *,
    now: Optional[datetime] = None,
    placement: Optional[str] = None,
    country: Optional[str] = None,
) -> bool:
    if data.get("isActive") is not True:
        return False
    if placement and str(data.get("placement") or "") != placement:
        return False
    if country:
        ad_country = str(data.get("countryCode") or "global").strip().lower()
        if ad_country not in {"global", country.strip().lower()}:
            return False
    current = now or _utcnow()
    try:
        start_at = _parse_time(data.get("startAt"))
        end_at = _parse_time(data.get("endAt"))
    except ValueError:
        return False
    if start_at and current < start_at:
        return False
    if end_at and current > end_at:
        return False
    return True


def _collection():
    if db is None:
        raise HTTPException(status_code=503, detail="Firebase is not configured")
    return db.collection("ads")


def _public_view(doc_id: str, data: dict) -> dict:
    view = dict(data)
    view["id"] = doc_id
    return view


class BannerAdService:
    def list_active(
        self,
        *,
        placement: Optional[str] = None,
        country: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        limit = max(1, min(int(limit or 20), 50))
        placement_key = (placement or "").strip().lower() or None
        country_key = (country or "").strip().lower() or None
        from services.ttl_cache import cached, owner_id

        collection = _collection()
        docs = cached(
            f"banners_active:{owner_id(collection)}",
            lambda: list(collection.where("isActive", "==", True).limit(100).stream()),
        )
        now = _utcnow()
        items = []
        for doc in docs:
            data = doc.to_dict() or {}
            if is_live_banner(data, now=now, placement=placement_key, country=country_key):
                items.append(_public_view(doc.id, data))
        items.sort(key=lambda item: (-int(item.get("priority") or 0), str(item.get("id") or "")))
        return items[:limit]

    def list_admin(
        self,
        *,
        placement: Optional[str] = None,
        active: Optional[bool] = None,
        limit: int = 100,
    ) -> list[dict]:
        limit = max(1, min(int(limit or 100), 200))
        placement_key = (placement or "").strip().lower() or None
        docs = list(_collection().limit(200).stream())
        items = []
        for doc in docs:
            data = doc.to_dict() or {}
            if placement_key and str(data.get("placement") or "") != placement_key:
                continue
            if active is not None and data.get("isActive") is not active:
                continue
            items.append(_public_view(doc.id, data))
        items.sort(key=lambda item: (-int(item.get("priority") or 0), str(item.get("id") or "")))
        return items[:limit]

    def create(self, payload: dict) -> dict:
        stored = prepare_banner(payload, creating=True)
        doc_id = uuid4().hex
        _collection().document(doc_id).set(stored)
        stored["id"] = doc_id
        return stored

    def update(self, ad_id: str, payload: dict) -> dict:
        clean_id = (ad_id or "").strip()
        if not clean_id:
            raise HTTPException(status_code=422, detail="Ad id is required")
        snap = _collection().document(clean_id).get()
        if not snap.exists:
            raise HTTPException(status_code=404, detail="Ad not found")
        existing = snap.to_dict() or {}
        stored = prepare_banner(payload, creating=False, existing=existing)
        _collection().document(clean_id).set(stored, merge=True)
        stored["id"] = clean_id
        return stored

    def delete(self, ad_id: str) -> dict:
        clean_id = (ad_id or "").strip()
        if not clean_id:
            raise HTTPException(status_code=422, detail="Ad id is required")
        ref = _collection().document(clean_id)
        snap = ref.get()
        if not snap.exists:
            raise HTTPException(status_code=404, detail="Ad not found")
        ref.delete()
        return {"ok": True, "deleted": True, "id": clean_id}


banner_ad_service = BannerAdService()
