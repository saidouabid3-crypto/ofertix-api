"""Shared rate limit for public write endpoints. Uses Redis when configured."""

from __future__ import annotations

import logging

from fastapi import HTTPException, Request

from core.redis_client import redis_client

logger = logging.getLogger("ofertix.ratelimit")


def client_subject(request: Request, user: dict | None = None) -> str:
    if user and user.get("uid"):
        return f"uid:{user['uid']}"
    device = (request.headers.get("x-device-id") or "").strip()
    if device:
        return f"device:{device[:128]}"
    host = request.client.host if request.client else "unknown"
    return f"ip:{host}"


def enforce_public_rate_limit(
    request: Request,
    *,
    bucket: str,
    user: dict | None = None,
    limit: int = 60,
    window_seconds: int = 60,
) -> None:
    subject = client_subject(request, user)
    key = f"rl:{bucket}:{subject}"
    try:
        client = redis_client.raw
        count = int(client.incr(key))
        if count == 1:
            client.expire(key, window_seconds)
    except Exception:
        logger.warning("Rate limit store failed open for %s", bucket)
        return
    if count > limit:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please wait a moment and try again.",
        )
