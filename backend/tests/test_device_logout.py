from fastapi import FastAPI
from fastapi.testclient import TestClient
from firebase_admin import firestore

from core.auth import require_user
from routes import devices
from services.device_push_service import _fcm_removal_patch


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


def test_push_binding_follows_phone_to_new_account_even_if_old_account_could_not_detach(monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import Mock
    import asyncio

    from services import device_push_service as device, push_notification_service as push

    rows = {("users", "old"): {"fcmToken": "legacy-unbound-device"}}

    class Ref:
        def __init__(self, path): self.path = path
        def get(self, transaction=None):
            data = deepcopy(rows.get(self.path))
            return SimpleNamespace(exists=data is not None, to_dict=lambda: data)

    class Writer:
        def set(self, ref, data, merge=False):
            self.update(ref, data, merge=merge)
        def update(self, ref, data, merge=True):
            target = rows.setdefault(ref.path, {}) if merge else {}
            for key, value in data.items():
                if value is firestore.DELETE_FIELD:
                    target.pop(key, None)
                elif isinstance(value, firestore.ArrayUnion):
                    target[key] = list(dict.fromkeys([*target.get(key, []), *value.values]))
                elif isinstance(value, firestore.ArrayRemove):
                    target[key] = [t for t in target.get(key, []) if t not in value.values]
                else:
                    target[key] = value
            rows[ref.path] = target
        def delete(self, ref): rows.pop(ref.path, None)
        def commit(self): pass

    class Db:
        def collection(self, name):
            return SimpleNamespace(document=lambda id_: Ref((name, id_)))
        def batch(self): return Writer()
        def transaction(self): return Writer()

    database = Db()
    monkeypatch.setattr(device, "db", database)
    monkeypatch.setattr(push, "db", database)
    monkeypatch.setattr(device.firestore, "transactional", lambda fn: fn)
    service = push.PushNotificationService()
    send = Mock(return_value=True)
    monkeypatch.setattr(service, "_send_fcm", send)
    shared, other = "shared-device-token", "second-device-token"
    device.save_fcm_token("old", other, "android")
    device.save_fcm_token("old", shared, "android")
    assert service.notify_new_message_sync(receiver_id="old", sender_name="fixture",
        listing_title="item", conversation_id="c") == "sent"
    assert {call.args[0] for call in send.call_args_list} == {shared, other}
    # Old logout cannot reach backend; the same installation registers later as new.
    device.save_fcm_token("new", shared, "android")

    def alert(uid):
        return asyncio.run(service.notify_price_drop(recipient_uid=uid, product_id="p",
            product_name="Kettle", old_price=20, new_price=9, currency="EUR"))

    send.reset_mock()
    assert alert("old") == 1
    assert {call.args[0] for call in send.call_args_list} == {other}
    assert device.detach_fcm_token("old", shared)["removed"]
    assert not device.delete_owned_binding(database, device._token_key(shared), "old")
    assert alert("new") == 1
    assert send.call_args.args[0] == shared
    assert send.call_args.args[3]["recipientUid"] == "new"
    assert device.detach_fcm_token("new", shared)["removed"]
    assert alert("new") == 0
    assert alert("missing") == 0
