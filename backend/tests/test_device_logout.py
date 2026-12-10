from fastapi import FastAPI
from fastapi.testclient import TestClient
from firebase_admin import firestore

from core.auth import require_user
from routes import devices
from services.saved_items_service import _fcm_removal_patch


def test_fcm_logout_removes_only_the_matching_device():
    token, other = "this-device-token", "different-token"
    changes = _fcm_removal_patch({"fcmToken": other, "fcmTokens": [token, other]}, token)
    assert changes == {"fcmTokens": firestore.ArrayRemove([token])}
    changes = _fcm_removal_patch({"fcmToken": token}, token)
    assert changes == {
        "fcmToken": firestore.DELETE_FIELD,
        "fcmTokenUpdatedAt": firestore.DELETE_FIELD,
    }
    assert _fcm_removal_patch({"fcmToken": other}, token) == {}


def test_fcm_detach_uses_authenticated_account_only(monkeypatch):
    app = FastAPI()
    app.include_router(devices.router)
    app.dependency_overrides[require_user] = lambda: {"uid": "session-owner"}
    calls = []

    def detach(uid, token):
        calls.append((uid, token))
        return {"ok": True, "removed": True}

    monkeypatch.setattr(devices, "detach_fcm_token", detach)
    client = TestClient(app)
    reply = client.request("DELETE", "/api/devices/fcm-token",
                           json={"token": "device-token", "userId": "someone-else"})
    assert reply.json() == {"ok": True, "removed": True}
    assert calls == [("session-owner", "device-token")]
