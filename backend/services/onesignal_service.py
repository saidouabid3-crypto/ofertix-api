"""OneSignal push delivery for price-drop alerts.

The Flutter app reads ONESIGNAL_APP_ID. The REST API key stays on the server.
When either value is missing, callers record an in-app notification instead.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

logger = logging.getLogger("ofertix.onesignal")

_API_URL = "https://api.onesignal.com/notifications"


def is_configured() -> bool:
    return bool(_app_id() and _rest_api_key())


def _app_id() -> str:
    return os.getenv("ONESIGNAL_APP_ID", "").strip()


def _rest_api_key() -> str:
    return os.getenv("ONESIGNAL_REST_API_KEY", "").strip()


async def send_to_user(
    *,
    user_id: str,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
) -> bool:
    """Send one push to the Firebase uid registered as a OneSignal external id.

    Returns False when OneSignal is not configured or the request fails.
    Never raises, and never logs the REST key.
    """
    external_id = (user_id or "").strip()
    if not external_id or not is_configured():
        return False

    payload = {
        "app_id": _app_id(),
        "target_channel": "push",
        "include_aliases": {"external_id": [external_id]},
        "headings": {"en": title[:120]},
        "contents": {"en": body[:240]},
        "data": {str(key): str(value) for key, value in (data or {}).items()},
    }
    headers = {
        "Authorization": f"Key {_rest_api_key()}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(_API_URL, headers=headers, json=payload)
        if response.status_code >= 400:
            logger.warning("OneSignal push failed with status %s", response.status_code)
            return False
        return True
    except httpx.HTTPError:
        logger.warning("OneSignal push request failed")
        return False
