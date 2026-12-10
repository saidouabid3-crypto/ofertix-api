from __future__ import annotations

import asyncio
import os
import time

from fastapi import Header, HTTPException
from firebase_admin import auth as firebase_auth

from core.firebase import db  # noqa: F401


def _verified_user_claims(authorization: str | None, *, check_revoked: bool = False) -> dict:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid Authorization header")
    token = parts[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty Firebase token")
    try:
        decoded = (
            firebase_auth.verify_id_token(token, check_revoked=True)
            if check_revoked else firebase_auth.verify_id_token(token)
        )
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired Firebase token")
    return decoded


def _user_from_claims(decoded: dict) -> dict:
    uid = decoded.get("uid")
    if not uid:
        raise HTTPException(status_code=401, detail="Invalid Firebase user")
    return {
        "uid": uid,
        "email": decoded.get("email") or "",
        "name": decoded.get("name") or "",
        "picture": decoded.get("picture") or "",
    }


def require_user(authorization: str | None = Header(default=None)) -> dict:
    return _user_from_claims(_verified_user_claims(authorization))


async def require_recent_user(authorization: str | None = Header(default=None)) -> dict:
    """Confirm recent sign-in for irreversible self-service actions."""
    decoded = await asyncio.to_thread(_verified_user_claims, authorization, check_revoked=True)
    auth_time = decoded.get("auth_time")
    now = int(time.time())
    if type(auth_time) is not int or not now - 300 <= auth_time <= now + 30:
        raise HTTPException(status_code=403, detail="RECENT_SIGN_IN_REQUIRED")
    return _user_from_claims(decoded)


def optional_user(authorization: str | None = Header(default=None)) -> dict | None:
    if not authorization:
        return None
    try:
        return require_user(authorization)
    except HTTPException:
        return None


def _is_admin_from_env(email: str) -> bool:
    admins = os.getenv("OFERTIX_ADMIN_EMAILS", "")
    allowed = {item.strip().lower() for item in admins.split(",") if item.strip()}
    return bool(email and email.lower().strip() in allowed)


def _is_admin_from_firestore_sync(uid: str) -> bool:
    try:
        doc = db.collection("users").document(uid).get()
        if not doc.exists:
            return False
        data = doc.to_dict() or {}
        role = str(data.get("role") or data.get("userRole") or "").lower().strip()
        return bool(
            data.get("isAdmin") is True
            or data.get("admin") is True
            or role in {"admin", "owner", "super_admin"}
        )
    except Exception:
        return False


def _is_banned_sync(uid: str) -> bool:
    try:
        doc = db.collection("users").document(uid).get()
        if not doc.exists:
            return False
        data = doc.to_dict() or {}
        status = str(data.get("status") or "").lower().strip()
        return bool(
            data.get("isBanned") is True
            or data.get("banned") is True
            or status == "banned"
        )
    except Exception:
        return False


async def require_active_user(authorization: str | None = Header(default=None)) -> dict:
    """require_user + ban enforcement. Use on user-generated write endpoints."""
    user = require_user(authorization)
    uid = user.get("uid") or ""
    is_banned = await asyncio.to_thread(_is_banned_sync, uid)
    if is_banned:
        raise HTTPException(status_code=403, detail="USER_BANNED")
    return user


async def is_admin_user(user: dict) -> bool:
    """True when the Firebase user is an admin via env allow-list or Firestore role."""
    email = user.get("email") or ""
    if _is_admin_from_env(email):
        return True
    uid = user.get("uid") or ""
    return await asyncio.to_thread(_is_admin_from_firestore_sync, uid)


async def require_admin(authorization: str | None = Header(default=None)) -> dict:
    user = require_user(authorization)
    if await is_admin_user(user):
        return user
    raise HTTPException(status_code=403, detail="Admin access required")
