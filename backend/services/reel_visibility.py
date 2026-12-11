"""Which smart reels are allowed on the public feed.

Approved reels stay. Hidden, unmoderated, and obvious test uploads do not.
This never deletes a document.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

_MASH = re.compile(r"^[bcdfghjklmnpqrstvwxyz]{3,12}$", re.IGNORECASE)
_TEST_STORES = {"mediam", "test", "demo", "asdf", "xxx", "oferix"}
# A reel titled only with the app's own name or a test word is a test upload,
# not an offer (for example 'ofertix' / 'ofertas empleo en Madrid').
_PLACEHOLDER_TITLES = {
    "ofertix", "opertix", "oferix", "alvenook", "test", "testing", "prueba",
    "pruebas", "demo", "asdf", "qwerty", "hola", "hello",
}


def _letters(value: Any) -> str:
    return re.sub(r"[^a-zA-Z]", "", str(value or ""))


def is_obvious_test_reel(reel: dict[str, Any]) -> bool:
    """Keyboard-mash titles such as 'vhjj' / 'chj', not a real offer."""
    title = str(reel.get("title") or "").strip()
    description = str(reel.get("description") or "").strip()
    store = str(reel.get("store") or "").strip().lower()
    title_letters = _letters(title)
    description_letters = _letters(description)
    if _MASH.fullmatch(title_letters) and (
        not description_letters or _MASH.fullmatch(description_letters) or len(description_letters) <= 4
    ):
        return True
    if title_letters.lower() in _PLACEHOLDER_TITLES:
        return True
    if store in _TEST_STORES and len(title_letters) <= 8 and _MASH.fullmatch(title_letters):
        return True
    return False


def _legacy_moderator_approval(reel: dict[str, Any]) -> bool:
    # Old admin approval wrote approved/adminModeratedAt but left the false
    # value used for initial pending uploads. Recover only that exact case.
    # An explicit policy or hide marker is not a legacy decision.
    moderated_at = reel.get("adminModeratedAt")
    return (
        isinstance(moderated_at, str)
        and bool(moderated_at.strip())
        and not reel.get("publicationPolicy")
        and not reel.get("hiddenReason")
        and not reel.get("deleted_at")
    )


def trusted_admin_upload(reel: dict[str, Any], provider_url: str) -> bool:
    """Used only after a trusted media upload and server-side role check."""
    parsed = urlparse(provider_url)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "res.cloudinary.com"
        and "/video/upload/" in parsed.path
        and not is_obvious_test_reel(reel)
    )


def invalidate_reel_feed() -> None:
    from services.ttl_cache import public_cache

    public_cache.invalidate("reels_approved:")


def is_public_feed_reel(reel: dict[str, Any]) -> bool:
    status = str(reel.get("status") or "").strip().lower()
    if status != "approved":
        return False
    if reel.get("visibleToUsers") is False and not _legacy_moderator_approval(reel):
        return False
    if is_obvious_test_reel(reel):
        return False
    return True


def hide_test_reel_update() -> dict[str, Any]:
    from datetime import datetime, timezone

    return {
        "status": "hidden",
        "visibleToUsers": False,
        "hiddenReason": "obvious_test_reel",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
