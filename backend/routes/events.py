from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request

from core.firebase import db

logger = logging.getLogger("ofertix.events")

router = APIRouter(prefix="/events", tags=["events"])

_ALLOWED_EVENTS = {
    "product-view",
    "offer-click",
    "ai-ask",
    "report-product",
}


_SECRET_KEYS = {"token", "authorization", "password", "secret", "apikey", "api_key"}
_MAX_KEYS = 20
_MAX_STRING = 300


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    if depth > 2:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if value != value or value in {float("inf"), float("-inf")}:
            return None
        return value
    if isinstance(value, str):
        return value[:_MAX_STRING]
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in list(value.items())[:10]:
            name = str(key)[:40]
            if name.lower() in _SECRET_KEYS:
                continue
            cleaned[name] = _sanitize_value(item, depth + 1)
        return cleaned
    return str(value)[:_MAX_STRING]


def _safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in list(payload.items())[:_MAX_KEYS]:
        name = str(key)[:80]
        if name.lower() in _SECRET_KEYS:
            continue
        cleaned[name] = _sanitize_value(value)
    return cleaned


@router.post("/{event_name}")
async def track_event(event_name: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
    if event_name not in _ALLOWED_EVENTS:
        return {"ok": True, "ignored": True}

    event = {
        "event": event_name,
        "payload": _safe_payload(payload),
        "path": str(request.url.path),
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }

    if db is None:
        logger.debug("analytics event dropped; firebase not configured")
        return {"ok": True, "stored": False}

    try:
        db.collection("analytics_events").add(event)
    except Exception as exc:
        logger.debug("analytics event dropped: %s", type(exc).__name__)
        return {"ok": True, "stored": False}

    return {"ok": True, "stored": True}
