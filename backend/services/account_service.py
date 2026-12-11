"""Export and delete the data Ofertix stores for one signed-in person.

Deletion is idempotent. Firestore writes stay within the 500-operation batch
limit. A failed step is recorded and the rest of the wipe continues. The
Firebase Auth user is removed only after Firestore work finishes without
errors, so a signed-in person can retry a partial failure.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from core.firebase import db
from services.device_push_service import DEVICE_BINDINGS, delete_owned_binding

logger = logging.getLogger("ofertix.account")

# Firestore rejects a batch above 500 writes. Stay under that ceiling.
MAX_BATCH_OPS = 400
PAGE_SIZE = 400
EXPORT_CAP = 1000

DELETED_PARTICIPANT_ID = "deleted-user"
DELETED_PARTICIPANT_NAME = "Cuenta eliminada"

_SECRET_PROFILE_KEYS = {
    "fcmToken",
    "fcmTokens",
    "fcmTokenUpdatedAt",
    "purchaseToken",
    "receiptData",
}

# Equality queries for documents this account owns. Media on these rows is
# not deleted from Cloudinary: favorites and alerts point at catalog photos.
_OWNED_FIELDS: tuple[tuple[str, str], ...] = (
    ("price_alerts", "userId"),
    ("favorites", "userId"),
    ("watchlist", "userId"),
    ("notifications", "userId"),
    ("user_generated_deals", "creator_id"),
    ("coupons", "created_by"),
    ("user_blocks", "blockerId"),
    ("user_blocks", "blockedUserId"),
    ("geo_store_deals", "userId"),
    ("geo_store_deals", "creatorId"),
    ("ai_usage_logs", "uid"),
    ("ai_deal_analyses", "user_id"),
    ("item_favorites", "userId"),
    ("community_votes", "user_id"),
    ("smart_reel_comments", "user_id"),
    ("smart_reel_messages", "sender_id"),
    ("reel_likes", "viewer_id"),
    ("reel_saves", "viewer_id"),
    ("reel_reports", "viewer_id"),
    ("item_reports", "userId"),
    ("item_reports", "reporterId"),
    ("marketplace_reports", "userId"),
    ("marketplace_reports", "reporterId"),
    ("product_reports", "userId"),
    ("product_reports", "reporterId"),
    ("product_reports", "uid"),
    ("local_offers", "merchant_id"),
    ("marketplace_reviews", "reviewer_id"),
    ("marketplace_reviews", "reviewee_id"),
    ("user_follows", "follower_id"),
    ("user_follows", "creator_id"),
    ("mystery_box_opens", "user_id"),
    ("mystery_box_rewards", "user_id"),
    ("chat_messages", "sender_id"),
    ("chat_messages", "senderId"),
    ("messages", "sender_id"),
    ("messages", "senderId"),
)

_LISTING_FIELDS = (
    "sellerId",
    "seller_id",
    "userId",
    "user_id",
    "ownerId",
    "owner_id",
    "creatorId",
    "creator_id",
)
_REEL_FIELDS = ("creator_id", "creatorId")
_HARVEST_COLLECTIONS = {
    "marketplace_items",
    "smart_reels",
    "user_generated_deals",
    "local_stores",
    "local_offers",
}
_LISTING_CHILDREN = (
    ("item_reports", "itemId"),
    ("marketplace_reports", "itemId"),
    ("marketplace_reviews", "listing_id"),
)
_STORE_CHILDREN = (("local_offers", "store_id"),)
_REEL_CHILDREN = (
    ("smart_reel_comments", "reel_id"),
    ("smart_reel_messages", "reel_id"),
    ("reel_likes", "reel_id"),
    ("reel_saves", "reel_id"),
    ("reel_reports", "reel_id"),
    ("reel_reports", "reelId"),
)
_CONVERSATION_LOOKUPS = (
    ("participants", "array_contains"),
    ("buyer_id", "=="),
    ("seller_id", "=="),
    ("creator_id", "=="),
)
_MESSAGE_COLLECTIONS = ("chat_messages", "messages")
_PUBLIC_ID_KEYS = {"publicId", "public_id", "imagePublicId", "videoPublicId"}
_VERSION_SEGMENT = re.compile(r"^v\d+$")
_TRANSFORM_SEGMENT = re.compile(
    r"^(?:c|w|h|f|q|so|g|e|a|b|dpr|fl|bo|r|ar|t|l|o|x|y|z|if|vs|vc|ac|af|br|pg|sp|du)_"
)


def _require_db():
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error(step: str, field: str, exc: BaseException) -> dict[str, str]:
    logger.warning("account step failed: %s %s %s", step, field, type(exc).__name__)
    return {"step": step, "field": field, "error": type(exc).__name__}


def _doc_id(doc: Any) -> str:
    return str(getattr(doc, "id", "") or "")


def _ref(database, collection: str, doc_id: str):
    return database.collection(collection).document(doc_id)


def parse_cloudinary_asset(url: str) -> dict[str, str] | None:
    """Return cloud, public id, and resource type for a Cloudinary delivery URL."""
    if not url or "res.cloudinary.com" not in url:
        return None
    cleaned = url.strip().split("?", 1)[0].split("#", 1)[0]
    marker = "res.cloudinary.com/"
    if marker not in cleaned:
        return None
    parts = [part for part in cleaned.split(marker, 1)[1].split("/") if part]
    if len(parts) < 4 or parts[2] != "upload":
        return None
    cloud, resource = parts[0], parts[1]
    if resource not in {"image", "video", "raw"}:
        return None
    rest = parts[3:]
    index = 0
    while index < len(rest):
        segment = rest[index]
        if _VERSION_SEGMENT.match(segment):
            index += 1
            break
        if "," in segment or _TRANSFORM_SEGMENT.match(segment):
            index += 1
            continue
        break
    public_parts = rest[index:]
    if not public_parts:
        return None
    public_id = "/".join(public_parts)
    leaf = public_id.rsplit("/", 1)[-1]
    if "." in leaf:
        public_id = public_id.rsplit(".", 1)[0]
    if not public_id or ".." in public_id or public_id.startswith("/"):
        return None
    resource_type = "video" if public_id.startswith("ofertix/smart_reels/") else resource
    return {"cloud": cloud, "public_id": public_id, "resource_type": resource_type}


def _harvest_media(data: Any, found: list[dict[str, str]]) -> None:
    if isinstance(data, dict):
        for key, value in data.items():
            if key in _PUBLIC_ID_KEYS and isinstance(value, str) and value and "http" not in value:
                kind = "video" if "smart_reels" in value or "video" in key.lower() else "image"
                found.append({"cloud": "", "public_id": value.strip().lstrip("/"), "resource_type": kind})
            else:
                _harvest_media(value, found)
        return
    if isinstance(data, list):
        for item in data:
            _harvest_media(item, found)
        return
    if isinstance(data, str) and "res.cloudinary.com" in data:
        parsed = parse_cloudinary_asset(data)
        if parsed:
            found.append(parsed)


def _cloudinary_plan(found: list[dict[str, str]]) -> tuple[list[tuple[str, str]], int]:
    """Return assets to destroy, and how many were skipped because Cloudinary is not configured.

    Delivery URLs for a different cloud name are left alone. They are not this
    project's files.
    """
    configured = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    ready = bool(
        configured
        and os.getenv("CLOUDINARY_API_KEY", "").strip()
        and os.getenv("CLOUDINARY_API_SECRET", "").strip()
    )
    unique: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    skipped = 0
    for asset in found:
        cloud = str(asset.get("cloud") or "")
        public_id = str(asset.get("public_id") or "").strip()
        resource_type = str(asset.get("resource_type") or "image")
        if not public_id:
            continue
        if cloud and configured and cloud != configured:
            continue
        key = (public_id, resource_type)
        if key in seen:
            continue
        seen.add(key)
        if not ready:
            skipped += 1
            continue
        unique.append(key)
    return unique, skipped


def _matching_docs(database, collection: str, field: str, op: str, value: str, limit: int):
    return list(database.collection(collection).where(field, op, value).limit(limit).stream())


def _commit(database, ops: list[tuple[str, Any, dict | None]], errors: list[dict[str, str]], step: str) -> int:
    """Apply writes in batches of at most 499. Returns how many ops were committed."""
    if not ops:
        return 0
    size = max(1, min(MAX_BATCH_OPS, 499))
    committed = 0
    for start in range(0, len(ops), size):
        chunk = ops[start : start + size]
        try:
            batch = database.batch()
            for kind, ref, payload in chunk:
                if kind == "delete":
                    batch.delete(ref)
                else:
                    batch.set(ref, payload or {}, merge=True)
            batch.commit()
            committed += len(chunk)
        except Exception as exc:
            errors.append(_error(step, "batch", exc))
            break
    return committed


def _delete_where(
    database,
    collection: str,
    field: str,
    value: str,
    *,
    op: str = "==",
    errors: list[dict[str, str]],
    media: list[dict[str, str]] | None = None,
    harvest: bool = False,
    stats: dict[str, int] | None = None,
) -> bool:
    """Delete every match. Returns False when a page could not be removed."""
    guard: tuple[str, ...] | None = None
    while True:
        try:
            docs = _matching_docs(database, collection, field, op, value, PAGE_SIZE)
        except Exception as exc:
            errors.append(_error(collection, field, exc))
            return False
        if not docs:
            return True
        page_ids = tuple(_doc_id(doc) for doc in docs)
        if page_ids == guard:
            errors.append({"step": collection, "field": field, "error": "unchanged_page"})
            return False
        ops = []
        for doc in docs:
            doc_id = _doc_id(doc)
            if not doc_id:
                continue
            if harvest and media is not None:
                _harvest_media(doc.to_dict() or {}, media)
            ops.append(("delete", _ref(database, collection, doc_id), None))
        committed = _commit(database, ops, errors, collection)
        if stats is not None:
            stats["deleted"] += committed
        if committed < len(ops):
            return False
        if len(docs) < PAGE_SIZE:
            return True
        guard = page_ids


def _purge_with_children(
    database,
    collection: str,
    fields: tuple[str, ...],
    uid: str,
    children: tuple[tuple[str, str], ...],
    *,
    errors: list[dict[str, str]],
    media: list[dict[str, str]],
    stats: dict[str, int],
) -> None:
    for field in fields:
        guard: tuple[str, ...] | None = None
        while True:
            try:
                docs = _matching_docs(database, collection, field, "==", uid, PAGE_SIZE)
            except Exception as exc:
                errors.append(_error(collection, field, exc))
                break
            if not docs:
                break
            page_ids = tuple(_doc_id(doc) for doc in docs if _doc_id(doc))
            if page_ids == guard:
                errors.append({"step": collection, "field": field, "error": "unchanged_page"})
                break
            child_ok = True
            for doc in docs:
                if collection in _HARVEST_COLLECTIONS:
                    _harvest_media(doc.to_dict() or {}, media)
            for parent_id in page_ids:
                for child_collection, child_field in children:
                    if not _delete_where(
                        database,
                        child_collection,
                        child_field,
                        parent_id,
                        errors=errors,
                        stats=stats,
                    ):
                        child_ok = False
            if not child_ok:
                break
            ops = [("delete", _ref(database, collection, doc_id), None) for doc_id in page_ids]
            committed = _commit(database, ops, errors, collection)
            stats["deleted"] += committed
            if committed < len(ops):
                break
            if len(docs) < PAGE_SIZE:
                break
            guard = page_ids


def _real_participants(data: dict[str, Any], uid: str) -> list[str]:
    found: list[str] = []
    for person in data.get("participants") or []:
        person = str(person or "")
        if person and person not in {uid, DELETED_PARTICIPANT_ID}:
            found.append(person)
    for field in ("buyer_id", "seller_id", "creator_id", "receiver_id"):
        person = str(data.get(field) or "")
        if person and person not in {uid, DELETED_PARTICIPANT_ID} and person not in found:
            found.append(person)
    return found


def _without_uid(values: Any, uid: str) -> list[str]:
    if not isinstance(values, list):
        return []
    return [str(item) for item in values if str(item or "") and str(item) != uid]


def _anonymize_conversation(data: dict[str, Any], uid: str) -> dict[str, Any]:
    participants = _without_uid(data.get("participants"), uid)
    if DELETED_PARTICIPANT_ID not in participants:
        participants.append(DELETED_PARTICIPANT_ID)
    names = {
        str(key): value
        for key, value in dict(data.get("participant_names") or {}).items()
        if str(key) != uid
    }
    names[DELETED_PARTICIPANT_ID] = DELETED_PARTICIPANT_NAME
    photos = {
        str(key): value
        for key, value in dict(data.get("participant_photos") or {}).items()
        if str(key) != uid
    }
    photos[DELETED_PARTICIPANT_ID] = ""
    unread = {
        str(key): value
        for key, value in dict(data.get("unread_counts") or {}).items()
        if str(key) != uid
    }
    states = {
        str(key): value
        for key, value in dict(data.get("participant_states") or {}).items()
        if str(key) != uid
    }
    deleted_at = {
        str(key): value
        for key, value in dict(data.get("deletedAt") or {}).items()
        if str(key) != uid
    }
    update: dict[str, Any] = {
        "participants": participants,
        "participant_names": names,
        "participant_photos": photos,
        "unread_counts": unread,
        "participant_states": states,
        "deletedFor": _without_uid(data.get("deletedFor"), uid),
        "archivedFor": _without_uid(data.get("archivedFor"), uid),
        "deletedAt": deleted_at,
        "updated_at": _now(),
    }
    for field in ("buyer_id", "seller_id", "creator_id", "last_sender_id", "receiver_id"):
        if str(data.get(field) or "") == uid:
            update[field] = DELETED_PARTICIPANT_ID
    if str(data.get("last_sender_id") or "") == uid:
        update["last_message"] = ""
        update["last_sender_id"] = DELETED_PARTICIPANT_ID
    return update


def _process_conversations(database, uid: str, errors: list[dict[str, str]], stats: dict[str, int]) -> None:
    seen: set[str] = set()
    for field, op in _CONVERSATION_LOOKUPS:
        guard: tuple[str, ...] | None = None
        while True:
            try:
                docs = _matching_docs(database, "conversations", field, op, uid, PAGE_SIZE)
            except Exception as exc:
                errors.append(_error("conversations", field, exc))
                break
            pending = [doc for doc in docs if _doc_id(doc) and _doc_id(doc) not in seen]
            page_ids = tuple(_doc_id(doc) for doc in pending)
            if not pending:
                break
            if page_ids == guard:
                errors.append({"step": "conversations", "field": field, "error": "unchanged_page"})
                break
            ops: list[tuple[str, Any, dict | None]] = []
            page_failed = False
            for doc in pending:
                doc_id = _doc_id(doc)
                seen.add(doc_id)
                data = doc.to_dict() or {}
                if _real_participants(data, uid):
                    ops.append(("set", _ref(database, "conversations", doc_id), _anonymize_conversation(data, uid)))
                    continue
                messages_ok = True
                for message_collection in _MESSAGE_COLLECTIONS:
                    if not _delete_where(
                        database,
                        message_collection,
                        "conversation_id",
                        doc_id,
                        errors=errors,
                        stats=stats,
                    ):
                        messages_ok = False
                if not messages_ok:
                    page_failed = True
                    continue
                ops.append(("delete", _ref(database, "conversations", doc_id), None))
            committed = _commit(database, ops, errors, "conversations")
            for kind, _ref_obj, _payload in ops[:committed]:
                if kind == "delete":
                    stats["deleted"] += 1
                    stats["conversationsDeleted"] += 1
                else:
                    stats["anonymized"] += 1
            if committed < len(ops):
                page_failed = True
            if page_failed:
                break
            if len(docs) < PAGE_SIZE:
                break
            guard = page_ids


def _scrub_profile(profile: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in profile.items() if key not in _SECRET_PROFILE_KEYS}


def _row(doc: Any) -> dict[str, Any]:
    data = doc.to_dict() or {}
    data["id"] = _doc_id(doc) or data.get("id")
    return data


def _export_rows(
    database,
    collection: str,
    field: str,
    value: str,
    *,
    op: str = "==",
    errors: list[dict[str, str]],
    truncated: list[str],
) -> list[dict[str, Any]]:
    try:
        docs = _matching_docs(database, collection, field, op, value, EXPORT_CAP)
    except Exception as exc:
        errors.append(_error(collection, field, exc))
        return []
    if len(docs) >= EXPORT_CAP and collection not in truncated:
        truncated.append(collection)
    return [_row(doc) for doc in docs]


def _merge_rows(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rows in groups:
        for row in rows:
            row_id = str(row.get("id") or "")
            if row_id and row_id in seen:
                continue
            if row_id:
                seen.add(row_id)
            merged.append(row)
    return merged


def _destroy_cloudinary(assets: list[tuple[str, str]]) -> dict[str, Any]:
    name = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    key = os.getenv("CLOUDINARY_API_KEY", "").strip()
    secret = os.getenv("CLOUDINARY_API_SECRET", "").strip()
    if not assets:
        return {"deleted": 0, "errors": 0, "configured": bool(name and key and secret)}
    if not (name and key and secret):
        return {"deleted": 0, "errors": 0, "configured": False, "skipped": len(assets)}
    import cloudinary
    import cloudinary.uploader

    cloudinary.config(cloud_name=name, api_key=key, api_secret=secret, secure=True)
    deleted = 0
    errors = 0
    for public_id, resource_type in assets:
        try:
            result = cloudinary.uploader.destroy(
                public_id,
                resource_type=resource_type,
                invalidate=True,
            )
            status = str((result or {}).get("result") or "")
            if status in {"ok", "not found"}:
                deleted += 1
            else:
                errors += 1
                logger.warning("cloudinary destroy returned %s", status or "empty")
        except Exception as exc:
            errors += 1
            logger.warning("cloudinary destroy failed: %s", type(exc).__name__)
    return {"deleted": deleted, "errors": errors, "configured": True}


def _delete_push_subscription(uid: str) -> dict[str, Any]:
    """Drop the OneSignal user addressed by this Firebase uid. FCM lives on the profile."""
    app_id = os.getenv("ONESIGNAL_APP_ID", "").strip()
    key = os.getenv("ONESIGNAL_REST_API_KEY", "").strip()
    if not app_id or not key:
        return {"ok": True, "status": "not_configured"}
    import httpx

    url = f"https://api.onesignal.com/apps/{app_id}/users/by/external_id/{uid}"
    try:
        response = httpx.delete(url, headers={"Authorization": f"Key {key}"}, timeout=10.0)
    except Exception as exc:
        logger.warning("push subscription delete failed: %s", type(exc).__name__)
        return {"ok": False, "status": "error"}
    if response.status_code in {200, 202, 204, 404}:
        return {"ok": True, "status": "absent" if response.status_code == 404 else "deleted"}
    logger.warning("push subscription delete status %s", response.status_code)
    return {"ok": False, "status": "http_error"}


def _delete_auth_user(uid: str) -> str:
    from firebase_admin import auth as firebase_auth

    try:
        firebase_auth.delete_user(uid)
    except Exception as exc:
        code = str(getattr(exc, "code", "") or "")
        if exc.__class__.__name__ == "UserNotFoundError" or code == "USER_NOT_FOUND":
            return "absent"
        if "user not found" in str(exc).lower():
            return "absent"
        raise
    return "deleted"


def export_account(uid: str) -> dict[str, Any]:
    database = _require_db()
    uid = str(uid or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail="Missing account id")
    errors: list[dict[str, str]] = []
    truncated: list[str] = []
    try:
        user_doc = database.collection("users").document(uid).get()
        exists = bool(getattr(user_doc, "exists", False))
        profile = _scrub_profile(user_doc.to_dict() or {}) if exists else {}
    except Exception as exc:
        errors.append(_error("users", "id", exc))
        profile = {}

    grouped: dict[str, list[list[dict[str, Any]]]] = {}
    for collection, field in _OWNED_FIELDS:
        grouped.setdefault(collection, []).append(
            _export_rows(database, collection, field, uid, errors=errors, truncated=truncated)
        )
    for field in _LISTING_FIELDS:
        grouped.setdefault("marketplace_items", []).append(
            _export_rows(database, "marketplace_items", field, uid, errors=errors, truncated=truncated)
        )
    for field in _REEL_FIELDS:
        grouped.setdefault("smart_reels", []).append(
            _export_rows(database, "smart_reels", field, uid, errors=errors, truncated=truncated)
        )
    grouped.setdefault("local_stores", []).append(
        _export_rows(database, "local_stores", "merchant_id", uid, errors=errors, truncated=truncated)
    )
    for field, op in _CONVERSATION_LOOKUPS:
        grouped.setdefault("conversations", []).append(
            _export_rows(
                database,
                "conversations",
                field,
                uid,
                op=op,
                errors=errors,
                truncated=truncated,
            )
        )

    payload: dict[str, Any] = {
        "format": "alvenook-account-export-v1",
        "uid": uid,
        "profile": profile,
    }
    for collection, groups in grouped.items():
        payload[collection] = _merge_rows(groups)

    messages = _merge_rows(
        [
            _export_rows(database, collection, "sender_id", uid, errors=errors, truncated=truncated)
            for collection in _MESSAGE_COLLECTIONS
        ]
        + [
            _export_rows(database, collection, "senderId", uid, errors=errors, truncated=truncated)
            for collection in _MESSAGE_COLLECTIONS
        ]
    )
    for conversation in payload.get("conversations") or []:
        conversation_id = str(conversation.get("id") or "")
        if not conversation_id or len(messages) >= EXPORT_CAP:
            if len(messages) >= EXPORT_CAP and "messages" not in truncated:
                truncated.append("messages")
            break
        for collection in _MESSAGE_COLLECTIONS:
            messages = _merge_rows(
                [
                    messages,
                    _export_rows(
                        database,
                        collection,
                        "conversation_id",
                        conversation_id,
                        errors=errors,
                        truncated=truncated,
                    ),
                ]
            )
    payload["messages"] = messages[:EXPORT_CAP]
    try:
        streak = database.collection("user_streaks").document(uid).get()
        payload["user_streaks"] = _scrub_profile(streak.to_dict() or {}) if getattr(streak, "exists", False) else {}
    except Exception as exc:
        errors.append(_error("user_streaks", "id", exc))
        payload["user_streaks"] = {}
    try:
        record = database.collection("ugc_policy_acceptances").document(uid).get()
        payload["ugc_policy_acceptance"] = (record.to_dict() or {}) if record.exists else {}
    except Exception as exc:
        errors.append(_error("ugc_policy_acceptances", "id", exc))
    payload["truncated"] = truncated
    if errors:
        payload["exportErrors"] = errors
    return payload


def delete_account(uid: str) -> dict[str, Any]:
    database = _require_db()
    uid = str(uid or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail="Missing account id")

    errors: list[dict[str, str]] = []
    media: list[dict[str, str]] = []
    stats = {"deleted": 0, "anonymized": 0, "conversationsDeleted": 0}

    try:
        profile_snap = database.collection("users").document(uid).get()
        if getattr(profile_snap, "exists", False):
            _harvest_media(profile_snap.to_dict() or {}, media)
    except Exception as exc:
        errors.append(_error("users", "id", exc))

    for collection, field in _OWNED_FIELDS:
        _delete_where(
            database,
            collection,
            field,
            uid,
            errors=errors,
            media=media,
            harvest=collection in _HARVEST_COLLECTIONS,
            stats=stats,
        )

    try:
        # Recheck the device's current owner transactionally before deleting it.
        while True:
            devices = _matching_docs(database, DEVICE_BINDINGS, "userId", "==", uid, PAGE_SIZE)
            for device in devices:
                stats["deleted"] += int(delete_owned_binding(database, device.id, uid))
            if len(devices) < PAGE_SIZE:
                break
    except Exception as exc:
        errors.append(_error(DEVICE_BINDINGS, "userId", exc))

    _purge_with_children(
        database,
        "marketplace_items",
        _LISTING_FIELDS,
        uid,
        _LISTING_CHILDREN,
        errors=errors,
        media=media,
        stats=stats,
    )
    _purge_with_children(
        database,
        "smart_reels",
        _REEL_FIELDS,
        uid,
        _REEL_CHILDREN,
        errors=errors,
        media=media,
        stats=stats,
    )
    _purge_with_children(
        database,
        "local_stores",
        ("merchant_id",),
        uid,
        _STORE_CHILDREN,
        errors=errors,
        media=media,
        stats=stats,
    )
    _process_conversations(database, uid, errors, stats)

    profile_ops = [
        ("delete", _ref(database, "users", uid), None),
        ("delete", _ref(database, "user_streaks", uid), None),
        ("delete", _ref(database, "ugc_policy_acceptances", uid), None),
    ]
    if _commit(database, profile_ops, errors, "users") == len(profile_ops):
        stats["deleted"] += 1

    assets, skipped_media = _cloudinary_plan(media)
    try:
        cloudinary_result = _destroy_cloudinary(assets)
    except Exception as exc:
        errors.append(_error("cloudinary", "destroy", exc))
        cloudinary_result = {"deleted": 0, "errors": len(assets), "configured": True}
    if skipped_media:
        cloudinary_result = {**cloudinary_result, "skipped": skipped_media, "configured": False}

    try:
        push_result = _delete_push_subscription(uid)
    except Exception as exc:
        errors.append(_error("push", "subscription", exc))
        push_result = {"ok": False, "status": "error"}

    firestore_errors = [item for item in errors if item.get("step") not in {"cloudinary", "push"}]
    auth_deleted = False
    auth_state = "skipped"
    if not firestore_errors:
        try:
            auth_state = _delete_auth_user(uid)
            auth_deleted = auth_state in {"deleted", "absent"}
        except Exception as exc:
            errors.append(_error("auth", "user", exc))
            auth_state = "error"

    peripheral_errors = (cloudinary_result.get("errors") or 0) > 0 or not push_result.get("ok", True)
    partial = bool(errors) or peripheral_errors or skipped_media > 0
    retryable = (not auth_deleted) and (bool(firestore_errors) or auth_state == "error")
    return {
        "ok": auth_deleted and not firestore_errors,
        "deleted": stats["deleted"],
        "anonymized": stats["anonymized"],
        "conversationsDeleted": stats["conversationsDeleted"],
        "authDeleted": auth_deleted,
        "authState": auth_state,
        "cloudinary": cloudinary_result,
        "push": push_result,
        "partial": partial,
        "retryable": retryable,
        "errors": errors,
    }
