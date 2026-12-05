"""Small in-process TTL cache for public Firestore reads.

Why: the free Firestore quota (50k reads/day) ran out because every public
request re-read the same documents. Each cached loader runs at most once per
TTL per process, and when Firestore raises a quota or availability error the
last good value is served (stale) instead of a 503.

TTL comes from PUBLIC_CACHE_TTL_SECONDS (default 600, clamped 30..3600).
Stale values are kept for PUBLIC_CACHE_STALE_SECONDS (default 86400).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

try:  # pragma: no cover - import guard
    from google.api_core.exceptions import (
        DeadlineExceeded,
        InternalServerError,
        ResourceExhausted,
        ServiceUnavailable,
        TooManyRequests,
    )

    STALE_ERRORS: tuple[type[BaseException], ...] = (
        ResourceExhausted,
        TooManyRequests,
        DeadlineExceeded,
        ServiceUnavailable,
        InternalServerError,
    )
except ImportError:  # pragma: no cover
    STALE_ERRORS = ()


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def default_ttl() -> int:
    return _env_int("PUBLIC_CACHE_TTL_SECONDS", 600, 30, 3600)


def stale_ttl() -> int:
    return _env_int("PUBLIC_CACHE_STALE_SECONDS", 86400, 60, 7 * 86400)


def is_quota_error(exc: BaseException) -> bool:
    if STALE_ERRORS and isinstance(exc, STALE_ERRORS):
        return True
    name = type(exc).__name__
    text = str(exc).lower()
    return name in {"ResourceExhausted", "TooManyRequests"} or "quota" in text


class TTLCache:
    def __init__(self, max_entries: int = 512) -> None:
        self._data: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._max = max_entries
        self.stats = {"hit": 0, "miss": 0, "stale": 0}

    def _lock(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = threading.Lock()
            return lock

    def peek(self, key: str) -> Any | None:
        entry = self._data.get(key)
        return None if entry is None else entry[1]

    def get_or_load(self, key: str, loader: Callable[[], T], ttl: int | None = None) -> T:
        ttl = default_ttl() if ttl is None else ttl
        now = time.monotonic()
        entry = self._data.get(key)
        if entry is not None and now - entry[0] < ttl:
            self.stats["hit"] += 1
            return entry[1]
        with self._lock(key):
            entry = self._data.get(key)
            now = time.monotonic()
            if entry is not None and now - entry[0] < ttl:
                self.stats["hit"] += 1
                return entry[1]
            try:
                value = loader()
            except Exception as exc:
                if entry is not None and is_quota_error(exc) and now - entry[0] < stale_ttl():
                    self.stats["stale"] += 1
                    logger.warning("Serving stale cache for %s after %s", key, type(exc).__name__)
                    return entry[1]
                raise
            self.stats["miss"] += 1
            if len(self._data) >= self._max and key not in self._data:
                oldest = min(self._data, key=lambda k: self._data[k][0])
                self._data.pop(oldest, None)
            self._data[key] = (time.monotonic(), value)
            return value

    def invalidate(self, prefix: str = "") -> int:
        keys = [k for k in list(self._data) if k.startswith(prefix)]
        for k in keys:
            self._data.pop(k, None)
        return len(keys)


public_cache = TTLCache()


def cached(key: str, loader: Callable[[], T], ttl: int | None = None) -> T:
    return public_cache.get_or_load(key, loader, ttl)


def owner_id(collection: Any) -> str:
    """Stable cache scope: the Firestore client behind a collection ref.

    Collection refs are often rebuilt per request, so their id() changes; the
    client is long-lived. Fakes without _client fall back to their own id().
    """
    client = getattr(collection, "_client", None)
    path = getattr(collection, "id", "")
    return f"{id(client if client is not None else collection)}:{path}"
