"""Cheap Firestore probe for /health (one doc read, cached 60 s)."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

from services.ttl_cache import is_quota_error

_lock = threading.Lock()
_last: dict[str, Any] = {"at": 0.0, "value": None}


def _ttl() -> float:
    try:
        return max(10.0, float(os.getenv("HEALTH_FIRESTORE_TTL_SECONDS", "60") or 60))
    except ValueError:
        return 60.0


def _probe(client: Any) -> dict[str, Any]:
    if client is None:
        return {"status": "not_configured", "ok": False}
    started = time.monotonic()
    try:
        client.collection("app_config").document("health_probe").get()
    except Exception as exc:  # noqa: BLE001 - report, never raise from /health
        return {
            "status": "quota_exceeded" if is_quota_error(exc) else "error",
            "ok": False,
            "error": type(exc).__name__,
        }
    return {"status": "ok", "ok": True, "latencyMs": round((time.monotonic() - started) * 1000)}


def firestore_status(client: Any) -> dict[str, Any]:
    now = time.monotonic()
    with _lock:
        if _last["value"] is not None and now - _last["at"] < _ttl():
            return dict(_last["value"], cached=True)
        value = _probe(client)
        _last.update(at=time.monotonic(), value=value)
        return dict(value, cached=False)


def reset() -> None:
    with _lock:
        _last.update(at=0.0, value=None)
