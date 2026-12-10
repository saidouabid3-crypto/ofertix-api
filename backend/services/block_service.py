"""Blocks owned by the signed-in user. The blocked person cannot see or edit them."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

_AUTHOR_FIELDS = ("creator_id", "creatorId", "sellerId", "ownerId", "userId")


def _require_db():
    from core.firebase import db

    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _doc_id(blocker_id: str, blocked_user_id: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in blocked_user_id)[:120]
    return f"{blocker_id}_{safe}"


def require_contact_allowed(database, sender_id: str, recipient_id: str) -> None:
    """Check both members' settings before any conversation write."""
    if database is None:
        raise HTTPException(status_code=503, detail="Messaging is temporarily unavailable")
    for blocker, blocked in ((sender_id, recipient_id), (recipient_id, sender_id)):
        try:
            snapshot = database.collection("user_blocks").document(_doc_id(blocker, blocked)).get()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Messaging is temporarily unavailable") from exc
        record = (snapshot.to_dict() or {}) if snapshot.exists else {}
        if record.get("blockerId") == blocker and record.get("blockedUserId") == blocked:
            # Do not reveal which member configured the block.
            raise PermissionError("This conversation is unavailable")


def _public(doc_id: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc_id,
        "blockerId": str(data.get("blockerId") or ""),
        "userId": str(data.get("blockedUserId") or data.get("userId") or ""),
        "reason": str(data.get("reason") or ""),
        "createdAt": data.get("createdAt"),
    }


def blocked_ids(blocker_id: str) -> set[str]:
    from core.firebase import db

    if not blocker_id or db is None:
        return set()
    try:
        docs = list(db.collection("user_blocks").where("blockerId", "==", blocker_id).limit(500).stream())
    except Exception:
        return set()
    found = set()
    for doc in docs:
        blocked = str((doc.to_dict() or {}).get("blockedUserId") or "")
        if blocked:
            found.add(blocked)
    return found


def hides_author(item: dict[str, Any], blocked: set[str]) -> bool:
    if not blocked:
        return False
    for field in _AUTHOR_FIELDS:
        author = str(item.get(field) or "")
        if author and author in blocked:
            return True
    return False


def create_block(blocker_id: str, blocked_user_id: str, reason: str = "") -> dict[str, Any]:
    database = _require_db()
    blocked_user_id = blocked_user_id.strip()
    if not blocked_user_id:
        raise HTTPException(status_code=422, detail="userId is required")
    if blocked_user_id == blocker_id:
        raise HTTPException(status_code=400, detail="You cannot block yourself")
    doc_id = _doc_id(blocker_id, blocked_user_id)
    ref = database.collection("user_blocks").document(doc_id)
    existing = ref.get()
    if existing.exists:
        data = existing.to_dict() or {}
        if data.get("blockerId") != blocker_id:
            raise HTTPException(status_code=404, detail="Block not found")
        return {"created": False, "block": _public(doc_id, data)}
    payload = {
        "blockerId": blocker_id,
        "blockedUserId": blocked_user_id,
        "reason": reason.strip()[:200],
        "createdAt": _now(),
    }
    ref.set(payload)
    return {"created": True, "block": _public(doc_id, payload)}


def list_blocks(blocker_id: str) -> dict[str, Any]:
    database = _require_db()
    docs = database.collection("user_blocks").where("blockerId", "==", blocker_id).limit(200).stream()
    items = [_public(doc.id, doc.to_dict() or {}) for doc in docs]
    items.sort(key=lambda row: str(row.get("createdAt") or ""), reverse=True)
    return {"items": items, "count": len(items)}


def get_block(blocker_id: str, blocked_user_id: str) -> dict[str, Any]:
    database = _require_db()
    doc_id = _doc_id(blocker_id, blocked_user_id.strip())
    snap = database.collection("user_blocks").document(doc_id).get()
    data = snap.to_dict() if snap.exists else None
    if not data or data.get("blockerId") != blocker_id:
        raise HTTPException(status_code=404, detail="Block not found")
    return _public(doc_id, data)


def delete_block(blocker_id: str, blocked_user_id: str) -> dict[str, Any]:
    database = _require_db()
    doc_id = _doc_id(blocker_id, blocked_user_id.strip())
    ref = database.collection("user_blocks").document(doc_id)
    snap = ref.get()
    data = snap.to_dict() if snap.exists else None
    if not data or data.get("blockerId") != blocker_id:
        raise HTTPException(status_code=404, detail="Block not found")
    ref.delete()
    return {"ok": True, "deleted": True, "userId": blocked_user_id.strip()}
