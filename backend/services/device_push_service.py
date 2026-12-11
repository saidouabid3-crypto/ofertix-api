"""Private per-installation binding for FCM delivery."""

from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from fastapi import HTTPException
from firebase_admin import firestore

from core.firebase import db

DEVICE_BINDINGS = "fcm_device_bindings"


def _token_key(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def _validated(token: str) -> str:
    cleaned = token.strip()
    if not 10 <= len(cleaned) <= 4096:
        raise HTTPException(status_code=400, detail="Invalid device token")
    return cleaned


def _database():
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def token_is_bound_to(database, token: str, uid: str) -> bool:
    """Fail closed for legacy unbound devices or stale profile entries."""
    ref = database.collection(DEVICE_BINDINGS).document(_token_key(token))
    snapshot = ref.get()
    return bool(snapshot.exists and (snapshot.to_dict() or {}).get("userId") == uid)


def save_fcm_token(uid: str, token: str, platform: str) -> dict[str, Any]:
    clean = _validated(token)
    database = _database()
    user = database.collection("users").document(uid)
    device = database.collection(DEVICE_BINDINGS).document(_token_key(clean))
    now = datetime.now(timezone.utc).isoformat()
    # Both rows are committed together; registering B after a missed/offline
    # detach changes the sole binding, even if A's profile cached the token.
    batch = database.batch()
    batch.set(user, {
        "fcmToken": clean,
        "fcmTokens": firestore.ArrayUnion([clean]),
        "fcmTokenUpdatedAt": now,
        "platform": platform[:20],
    }, merge=True)
    batch.set(device, {"userId": uid, "updatedAt": now})
    batch.commit()
    return {"ok": True}


def _fcm_removal_patch(data: dict[str, Any], token: str) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if data.get("fcmToken") == token:
        changes["fcmToken"] = firestore.DELETE_FIELD
        changes["fcmTokenUpdatedAt"] = firestore.DELETE_FIELD
    old_tokens = data.get("fcmTokens")
    if isinstance(old_tokens, list) and token in old_tokens:
        changes["fcmTokens"] = firestore.ArrayRemove([token])
    return changes


def detach_fcm_token(uid: str, token: str) -> dict[str, Any]:
    clean = _validated(token)
    database = _database()
    user = database.collection("users").document(uid)
    device = database.collection(DEVICE_BINDINGS).document(_token_key(clean))

    @firestore.transactional
    def detach(tx):
        user_snapshot = user.get(transaction=tx)
        binding = device.get(transaction=tx)
        changes = _fcm_removal_patch(user_snapshot.to_dict() or {}, clean) if user_snapshot.exists else {}
        owns_binding = binding.exists and (binding.to_dict() or {}).get("userId") == uid
        if changes:
            tx.update(user, changes)
        if owns_binding:
            tx.delete(device)
        return bool(changes or owns_binding)

    return {"ok": True, "removed": detach(database.transaction())}

def delete_owned_binding(database, key: str, uid: str) -> bool:
    """An account purge must not remove a device that has switched owners."""
    ref = database.collection(DEVICE_BINDINGS).document(key)

    @firestore.transactional
    def remove(tx):
        snapshot = ref.get(transaction=tx)
        if not snapshot.exists or (snapshot.to_dict() or {}).get("userId") != uid:
            return False
        tx.delete(ref)
        return True

    return remove(database.transaction())
