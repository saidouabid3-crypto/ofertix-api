"""Verify store receipts before granting premium. Never trusts a client flag."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import HTTPException

from core.firebase import db

logger = logging.getLogger("ofertix.premium")


def _require_db():
    if db is None:
        raise HTTPException(status_code=503, detail="Ofertix data service is not configured")
    return db


def _grant(uid: str, *, store: str, product_id: str, expires_at: str | None) -> dict[str, Any]:
    database = _require_db()
    now = datetime.now(timezone.utc).isoformat()
    payload = {
        "premium": True,
        "isPremium": True,
        "premiumStore": store,
        "premiumProductId": product_id,
        "premiumExpiresAt": expires_at,
        "premiumVerifiedAt": now,
    }
    database.collection("users").document(uid).set(payload, merge=True)
    return {"premium": True, "store": store, "productId": product_id, "expiresAt": expires_at}


def verify_google_play(*, uid: str, product_id: str, purchase_token: str) -> dict[str, Any]:
    package_name = os.getenv("GOOGLE_PLAY_PACKAGE_NAME", "").strip()
    raw = os.getenv("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()
    if not package_name or not raw:
        raise HTTPException(
            status_code=503,
            detail="Google Play billing is not configured. Set GOOGLE_PLAY_PACKAGE_NAME and GOOGLE_PLAY_SERVICE_ACCOUNT_JSON.",
        )
    try:
        info = json.loads(raw)
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_info(
            info,
            scopes=["https://www.googleapis.com/auth/androidpublisher"],
        )
        creds.refresh(Request())
        token = creds.token
    except Exception as exc:
        logger.error("Google Play credentials could not be used: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Google Play credentials were rejected") from exc

    url = (
        "https://androidpublisher.googleapis.com/androidpublisher/v3/applications/"
        f"{package_name}/purchases/products/{product_id}/tokens/{purchase_token}"
    )
    response = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15.0)
    if response.status_code != 200:
        raise HTTPException(status_code=402, detail="Google Play did not accept this purchase")
    body = response.json()
    if int(body.get("purchaseState", 1)) != 0:
        raise HTTPException(status_code=402, detail="Google Play purchase is not active")
    return _grant(uid, store="google_play", product_id=product_id, expires_at=None)


def verify_app_store(*, uid: str, receipt_data: str, product_id: str) -> dict[str, Any]:
    shared_secret = os.getenv("APPLE_SHARED_SECRET", "").strip()
    bundle_id = os.getenv("APPLE_BUNDLE_ID", "").strip()
    if not shared_secret or not bundle_id:
        raise HTTPException(
            status_code=503,
            detail="App Store billing is not configured. Set APPLE_SHARED_SECRET and APPLE_BUNDLE_ID.",
        )
    payload = {"receipt-data": receipt_data, "password": shared_secret, "exclude-old-transactions": True}
    response = httpx.post("https://buy.itunes.apple.com/verifyReceipt", json=payload, timeout=15.0)
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="App Store verification failed")
    body = response.json()
    if body.get("status") == 21007:
        response = httpx.post("https://sandbox.itunes.apple.com/verifyReceipt", json=payload, timeout=15.0)
        body = response.json()
    if body.get("status") != 0:
        raise HTTPException(status_code=402, detail="App Store did not accept this receipt")
    receipt = body.get("receipt") or {}
    if receipt.get("bundle_id") != bundle_id:
        raise HTTPException(status_code=402, detail="Receipt is for a different app")
    items = (body.get("latest_receipt_info") or receipt.get("in_app") or [])
    match = next((item for item in items if item.get("product_id") == product_id), None)
    if match is None:
        raise HTTPException(status_code=402, detail="Receipt does not include this product")
    expires = match.get("expires_date")
    return _grant(uid, store="app_store", product_id=product_id, expires_at=expires)
