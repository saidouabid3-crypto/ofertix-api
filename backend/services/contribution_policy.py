"""Versioned, server-owned acceptance for user contributions."""

from datetime import datetime, timezone

from fastapi import HTTPException

from core import firebase

COLLECTION = "ugc_policy_acceptances"
VERSION = "community-2026-12-v1"


def _ref(uid: str):
    if firebase.db is None:
        raise HTTPException(503, detail="Community rules are temporarily unavailable")
    return firebase.db.collection(COLLECTION).document(uid)


def _status(data: dict) -> dict:
    accepted_at = data.get("acceptedAt")
    accepted = data.get("version") == VERSION and isinstance(accepted_at, str) and bool(accepted_at)
    return {
        "version": VERSION,
        "accepted": accepted,
        "acceptedAt": accepted_at if accepted else None,
    }


def status(uid: str) -> dict:
    snapshot = _ref(uid).get()
    return _status((snapshot.to_dict() or {}) if snapshot.exists else {})


def accept(uid: str, version: str) -> dict:
    if version != VERSION:
        raise HTTPException(
            409, detail={"code": "community_rules_updated", "version": VERSION}
        )
    ref = _ref(uid)
    snapshot = ref.get()
    existing = _status((snapshot.to_dict() or {}) if snapshot.exists else {})
    if existing["accepted"]:
        return existing
    accepted_at = datetime.now(timezone.utc).isoformat()
    ref.set({"version": VERSION, "acceptedAt": accepted_at})
    return {"version": VERSION, "accepted": True, "acceptedAt": accepted_at}
