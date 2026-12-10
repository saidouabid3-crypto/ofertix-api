"""Account export and the full delete path. Uses an in-memory Firestore stand-in."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("FIREBASE_REQUIRED", "false")

from core.auth import require_active_user, require_recent_user
from main import app
from services import account_service


class MemoryDb:
    def __init__(self):
        self.data: dict[str, dict[str, dict]] = {}
        self.commits: list[int] = []
        self.fail_queries: set[str] = set()
        self.fail_commits = 0

    def collection(self, name: str) -> "Collection":
        self.data.setdefault(name, {})
        return Collection(self, name)

    def batch(self) -> "Batch":
        return Batch(self)


class Snapshot:
    def __init__(self, database: MemoryDb, collection: str, doc_id: str):
        self._database = database
        self._collection = collection
        self.id = doc_id

    @property
    def exists(self) -> bool:
        return self.id in self._database.data.get(self._collection, {})

    def to_dict(self):
        row = self._database.data.get(self._collection, {}).get(self.id)
        if row is None:
            return None
        return dict(row)


class DocRef:
    def __init__(self, database: MemoryDb, collection: str, doc_id: str):
        self._database = database
        self._collection = collection
        self.id = doc_id
        database.data.setdefault(collection, {})

    def get(self) -> Snapshot:
        return Snapshot(self._database, self._collection, self.id)

    def delete(self) -> None:
        self._database.data[self._collection].pop(self.id, None)

    def set(self, data, merge=False) -> None:
        bucket = self._database.data.setdefault(self._collection, {})
        if merge and self.id in bucket:
            bucket[self.id].update(dict(data))
            return
        bucket[self.id] = dict(data)


class Query:
    def __init__(self, database: MemoryDb, collection: str, filters, limit):
        self.database = database
        self.collection = collection
        self.filters = filters
        self.row_limit = limit

    def where(self, field, op, value) -> "Query":
        return Query(self.database, self.collection, [*self.filters, (field, op, value)], self.row_limit)

    def limit(self, size: int) -> "Query":
        return Query(self.database, self.collection, self.filters, size)

    def stream(self):
        if self.collection in self.database.fail_queries:
            raise RuntimeError(f"query failed for {self.collection}")
        matched = []
        for doc_id, data in self.database.data.get(self.collection, {}).items():
            if self._matches(data):
                matched.append(Snapshot(self.database, self.collection, doc_id))
        matched.sort(key=lambda snap: snap.id)
        if self.row_limit is not None:
            matched = matched[: self.row_limit]
        return matched

    def _matches(self, data: dict) -> bool:
        for field, op, value in self.filters:
            current = data.get(field)
            if op == "==" and current != value:
                return False
            if op == "array_contains" and (not isinstance(current, list) or value not in current):
                return False
        return True


class Collection:
    def __init__(self, database: MemoryDb, name: str):
        self.database = database
        self.name = name

    def document(self, doc_id: str) -> DocRef:
        return DocRef(self.database, self.name, doc_id)

    def where(self, field, op, value) -> Query:
        return Query(self.database, self.name, [(field, op, value)], None)


class Batch:
    def __init__(self, database: MemoryDb):
        self.database = database
        self.ops = []

    def delete(self, ref: DocRef) -> None:
        self.ops.append(("delete", ref, None, False))

    def set(self, ref: DocRef, data, merge=False) -> None:
        self.ops.append(("set", ref, dict(data), merge))

    def commit(self) -> None:
        self.database.commits.append(len(self.ops))
        if self.database.fail_commits:
            self.database.fail_commits -= 1
            raise RuntimeError("commit failed")
        for kind, ref, data, merge in self.ops:
            if kind == "delete":
                ref.delete()
            else:
                ref.set(data, merge=merge)


def _put(database: MemoryDb, collection: str, doc_id: str, data: dict) -> None:
    database.data.setdefault(collection, {})[doc_id] = dict(data)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _install(monkeypatch, database: MemoryDb, auth_results: list[str] | None = None):
    destroyed: list[tuple[str, str]] = []
    auth_calls: list[str] = []
    results = list(auth_results or ["deleted"])

    monkeypatch.setattr(account_service, "db", database)
    monkeypatch.setenv("CLOUDINARY_CLOUD_NAME", "ofertix")
    monkeypatch.setenv("CLOUDINARY_API_KEY", "key")
    monkeypatch.setenv("CLOUDINARY_API_SECRET", "secret")

    def delete_auth(uid: str) -> str:
        auth_calls.append(uid)
        if not results:
            return "absent"
        return results.pop(0)

    def destroy(assets):
        destroyed.extend(assets)
        return {"deleted": len(assets), "errors": 0, "configured": True}

    monkeypatch.setattr(account_service, "_delete_auth_user", delete_auth)
    monkeypatch.setattr(account_service, "_destroy_cloudinary", destroy)
    monkeypatch.setattr(account_service, "_delete_push_subscription", lambda uid: {"ok": True, "status": "deleted"})
    return destroyed, auth_calls


def _seed_account(database: MemoryDb) -> None:
    _put(
        database,
        "users",
        "me",
        {
            "display_name": "Ana",
            "email": "ana@example.com",
            "fcmToken": "secret-device-token",
            "fcmTokens": ["secret-device-token"],
            "photo_url": "https://res.cloudinary.com/ofertix/image/upload/v1/ofertix/avatars/avatar_me.jpg",
        },
    )
    _put(database, "users", "other", {"display_name": "Luis", "fcmToken": "keep-other-token"})
    _put(database, "favorites", "fav-me", {"userId": "me", "productId": "p1", "image": "https://res.cloudinary.com/ofertix/image/upload/v1/catalog/p1.jpg"})
    _put(database, "favorites", "fav-other", {"userId": "other", "productId": "p2"})
    _put(database, "watchlist", "watch-me", {"userId": "me", "productId": "p1"})
    _put(database, "price_alerts", "alert-me", {"userId": "me", "productId": "p1"})
    _put(database, "notifications", "note-me", {"userId": "me", "title": "drop"})
    _put(database, "ai_usage_logs", "ai-1", {"uid": "me", "count": 2})
    _put(database, "ai_deal_analyses", "brain-1", {"user_id": "me", "query": "headphones"})
    _put(database, "user_blocks", "me_other", {"blockerId": "me", "blockedUserId": "other"})
    _put(database, "user_follows", "me_other", {"follower_id": "me", "creator_id": "other"})
    _put(database, "user_streaks", "me", {"user_id": "me", "mystery_box_streak": 3})
    _put(
        database,
        "marketplace_items",
        "listing-me",
        {
            "sellerId": "me",
            "userId": "me",
            "title": "Phone",
            "images": [
                "https://res.cloudinary.com/ofertix/image/upload/v171/ofertix/marketplace/img_phone.jpg"
            ],
            "coverImage": "https://res.cloudinary.com/ofertix/image/upload/v171/ofertix/marketplace/img_phone.jpg",
            "publicId": "ofertix/marketplace/img_phone",
        },
    )
    _put(
        database,
        "marketplace_items",
        "listing-other",
        {
            "sellerId": "other",
            "images": ["https://res.cloudinary.com/ofertix/image/upload/v1/ofertix/marketplace/img_keep.jpg"],
        },
    )
    _put(database, "item_reports", "report-1", {"itemId": "listing-me", "userId": "someone", "reason": "spam"})
    _put(
        database,
        "smart_reels",
        "reel-me",
        {
            "creator_id": "me",
            "title": "Deal",
            "video_mp4_url": "https://res.cloudinary.com/ofertix/video/upload/f_auto,q_auto:eco,w_720/v9/ofertix/smart_reels/reel_deal.mp4",
            "thumbnail_url": "https://res.cloudinary.com/ofertix/video/upload/so_1,w_720,f_jpg,q_auto/v9/ofertix/smart_reels/reel_deal.jpg",
        },
    )
    _put(
        database,
        "smart_reels",
        "reel-other-cloud",
        {
            "creator_id": "me",
            "video_mp4_url": "https://res.cloudinary.com/othercloud/video/upload/v1/ofertix/smart_reels/reel_foreign.mp4",
        },
    )
    _put(database, "smart_reels", "reel-other", {"creator_id": "other", "title": "Keep"})
    _put(database, "smart_reel_comments", "c-on-mine", {"reel_id": "reel-me", "user_id": "other", "text": "nice"})
    _put(database, "smart_reel_comments", "c-mine-elsewhere", {"reel_id": "reel-other", "user_id": "me", "text": "hi"})
    _put(database, "reel_likes", "other_reel-other", {"reel_id": "reel-other", "viewer_id": "other"})
    _put(
        database,
        "conversations",
        "conv-shared",
        {
            "participants": ["me", "other"],
            "participant_names": {"me": "Ana", "other": "Luis"},
            "participant_photos": {"me": "https://photo/ana", "other": "https://photo/luis"},
            "last_sender_id": "me",
            "last_message": "my secret",
            "buyer_id": "me",
            "seller_id": "other",
        },
    )
    _put(
        database,
        "chat_messages",
        "msg-mine",
        {"sender_id": "me", "sender_name": "Ana", "conversation_id": "conv-shared", "text": "my secret"},
    )
    _put(
        database,
        "chat_messages",
        "msg-other",
        {"sender_id": "other", "sender_name": "Luis", "conversation_id": "conv-shared", "text": "hello"},
    )
    _put(
        database,
        "messages",
        "legacy-mine",
        {"sender_id": "me", "conversation_id": "conv-shared", "text": "legacy secret"},
    )
    _put(
        database,
        "conversations",
        "conv-solo",
        {"participants": ["me"], "participant_names": {"me": "Ana"}, "last_sender_id": "me", "last_message": "alone"},
    )
    _put(
        database,
        "chat_messages",
        "msg-solo",
        {"sender_id": "me", "conversation_id": "conv-solo", "text": "alone"},
    )
    _put(
        database,
        "chat_messages",
        "msg-solo-orphan",
        {"sender_id": "ghost", "conversation_id": "conv-solo", "text": "orphan"},
    )


def test_cloudinary_parser_reads_public_id_and_resource_type():
    image = account_service.parse_cloudinary_asset(
        "https://res.cloudinary.com/ofertix/image/upload/v171/ofertix/marketplace/img_phone.jpg?x=1"
    )
    assert image == {
        "cloud": "ofertix",
        "public_id": "ofertix/marketplace/img_phone",
        "resource_type": "image",
    }
    video = account_service.parse_cloudinary_asset(
        "https://res.cloudinary.com/ofertix/video/upload/f_auto,q_auto:eco,w_720/v9/ofertix/smart_reels/reel_deal.mp4"
    )
    assert video["public_id"] == "ofertix/smart_reels/reel_deal"
    assert video["resource_type"] == "video"
    assert account_service.parse_cloudinary_asset("https://cdn.example.com/a.jpg") is None


def test_delete_removes_owned_data_and_anonymizes_shared_threads(monkeypatch):
    database = MemoryDb()
    _seed_account(database)
    destroyed, auth_calls = _install(monkeypatch, database)

    result = account_service.delete_account("me")

    assert result["ok"] is True
    assert result["retryable"] is False
    assert result["authDeleted"] is True
    assert result["anonymized"] == 1
    assert result["conversationsDeleted"] == 1
    assert auth_calls == ["me"]
    assert result["errors"] == []

    assert "me" not in database.data["users"]
    assert "me" not in database.data["user_streaks"]
    assert "fav-me" not in database.data["favorites"]
    assert database.data["favorites"]["fav-other"]["userId"] == "other"
    assert "watch-me" not in database.data["watchlist"]
    assert "alert-me" not in database.data["price_alerts"]
    assert "note-me" not in database.data["notifications"]
    assert "ai-1" not in database.data["ai_usage_logs"]
    assert "brain-1" not in database.data["ai_deal_analyses"]
    assert "me_other" not in database.data["user_blocks"]
    assert "me_other" not in database.data["user_follows"]
    assert "listing-me" not in database.data["marketplace_items"]
    assert "listing-other" in database.data["marketplace_items"]
    assert "report-1" not in database.data["item_reports"]
    assert "reel-me" not in database.data["smart_reels"]
    assert "reel-other-cloud" not in database.data["smart_reels"]
    assert "reel-other" in database.data["smart_reels"]
    assert "c-on-mine" not in database.data["smart_reel_comments"]
    assert "c-mine-elsewhere" not in database.data["smart_reel_comments"]
    assert "other_reel-other" in database.data["reel_likes"]

    assert "msg-mine" not in database.data["chat_messages"]
    assert "legacy-mine" not in database.data["messages"]
    assert database.data["chat_messages"]["msg-other"]["text"] == "hello"
    assert "conv-solo" not in database.data["conversations"]
    assert "msg-solo" not in database.data["chat_messages"]
    assert "msg-solo-orphan" not in database.data["chat_messages"]

    shared = database.data["conversations"]["conv-shared"]
    assert shared["participants"] == ["other", account_service.DELETED_PARTICIPANT_ID]
    assert "me" not in shared["participant_names"]
    assert shared["participant_names"]["other"] == "Luis"
    assert shared["participant_names"][account_service.DELETED_PARTICIPANT_ID] == "Cuenta eliminada"
    assert shared["participant_photos"][account_service.DELETED_PARTICIPANT_ID] == ""
    assert "Ana" not in shared["participant_names"].values()
    assert shared["last_message"] == ""
    assert shared["last_sender_id"] == account_service.DELETED_PARTICIPANT_ID
    assert shared["buyer_id"] == account_service.DELETED_PARTICIPANT_ID
    assert shared["seller_id"] == "other"
    assert database.data["users"]["other"]["fcmToken"] == "keep-other-token"

    destroyed_ids = {public_id for public_id, _kind in destroyed}
    assert "ofertix/avatars/avatar_me" in destroyed_ids
    assert "ofertix/marketplace/img_phone" in destroyed_ids
    assert "ofertix/smart_reels/reel_deal" in destroyed_ids
    assert "ofertix/marketplace/img_keep" not in destroyed_ids
    assert "catalog/p1" not in destroyed_ids
    assert "ofertix/smart_reels/reel_foreign" not in destroyed_ids
    assert destroyed.count(("ofertix/smart_reels/reel_deal", "video")) == 1
    assert all(size <= 499 for size in database.commits)
    assert account_service.MAX_BATCH_OPS <= 499


def test_second_delete_is_idempotent(monkeypatch):
    database = MemoryDb()
    _seed_account(database)
    destroyed, auth_calls = _install(monkeypatch, database, ["deleted", "absent"])

    first = account_service.delete_account("me")
    second = account_service.delete_account("me")

    assert first["ok"] is True
    assert second["ok"] is True
    assert second["authDeleted"] is True
    assert second["authState"] == "absent"
    assert second["anonymized"] == 0
    assert database.data["chat_messages"]["msg-other"]["text"] == "hello"
    assert database.data["conversations"]["conv-shared"]["seller_id"] == "other"
    assert auth_calls == ["me", "me"]
    assert destroyed


def test_batches_stay_under_the_firestore_limit(monkeypatch):
    database = MemoryDb()
    for index in range(5):
        _put(database, "favorites", f"fav-{index}", {"userId": "me", "productId": f"p{index}"})
    _put(database, "users", "me", {"display_name": "Ana"})
    _install(monkeypatch, database)
    monkeypatch.setattr(account_service, "PAGE_SIZE", 2)
    monkeypatch.setattr(account_service, "MAX_BATCH_OPS", 2)

    result = account_service.delete_account("me")

    assert result["ok"] is True
    assert database.data["favorites"] == {}
    assert database.commits
    assert all(size <= 2 for size in database.commits)


def test_query_failure_keeps_auth_user_and_stops_cleanly(monkeypatch):
    database = MemoryDb()
    _put(database, "favorites", "fav-me", {"userId": "me", "productId": "p1"})
    _put(database, "ai_usage_logs", "ai-1", {"uid": "me", "count": 1})
    _put(database, "users", "me", {"display_name": "Ana"})
    database.fail_queries.add("ai_usage_logs")
    _destroyed, auth_calls = _install(monkeypatch, database)

    result = account_service.delete_account("me")

    assert result["ok"] is False
    assert result["retryable"] is True
    assert result["authDeleted"] is False
    assert auth_calls == []
    assert "fav-me" not in database.data["favorites"]
    assert "ai-1" in database.data["ai_usage_logs"]
    assert any(item["step"] == "ai_usage_logs" for item in result["errors"])


def test_commit_failure_does_not_loop(monkeypatch):
    database = MemoryDb()
    _put(database, "favorites", "fav-me", {"userId": "me", "productId": "p1"})
    _put(database, "users", "me", {"display_name": "Ana"})
    database.fail_commits = 1
    _install(monkeypatch, database)

    result = account_service.delete_account("me")

    assert result["retryable"] is True
    assert "fav-me" in database.data["favorites"]
    assert len(database.commits) < 80


def test_cloudinary_error_still_closes_the_auth_account(monkeypatch):
    database = MemoryDb()
    _put(
        database,
        "users",
        "me",
        {"photo_url": "https://res.cloudinary.com/ofertix/image/upload/v1/ofertix/avatars/avatar_me.jpg"},
    )
    _install(monkeypatch, database)

    def destroy(assets):
        return {"deleted": 0, "errors": len(assets), "configured": True}

    monkeypatch.setattr(account_service, "_destroy_cloudinary", destroy)
    result = account_service.delete_account("me")

    assert result["ok"] is True
    assert result["authDeleted"] is True
    assert result["partial"] is True
    assert result["retryable"] is False
    assert "me" not in database.data["users"]


def test_unconfigured_cloudinary_is_reported_and_auth_still_closes(monkeypatch):
    database = MemoryDb()
    _put(
        database,
        "users",
        "me",
        {"photo_url": "https://res.cloudinary.com/ofertix/image/upload/v1/ofertix/avatars/avatar_me.jpg"},
    )
    _install(monkeypatch, database)
    monkeypatch.delenv("CLOUDINARY_CLOUD_NAME", raising=False)
    monkeypatch.delenv("CLOUDINARY_API_KEY", raising=False)
    monkeypatch.delenv("CLOUDINARY_API_SECRET", raising=False)

    result = account_service.delete_account("me")

    assert result["ok"] is True
    assert result["authDeleted"] is True
    assert result["partial"] is True
    assert result["cloudinary"]["configured"] is False
    assert result["cloudinary"]["skipped"] == 1
    assert "me" not in database.data["users"]


def test_export_returns_json_without_push_tokens(monkeypatch):
    database = MemoryDb()
    _seed_account(database)
    _install(monkeypatch, database)

    payload = account_service.export_account("me")

    assert payload["format"] == "alvenook-account-export-v1"
    assert payload["uid"] == "me"
    assert payload["profile"]["display_name"] == "Ana"
    assert payload["profile"]["email"] == "ana@example.com"
    assert "fcmToken" not in payload["profile"]
    assert "fcmTokens" not in payload["profile"]
    assert {row["id"] for row in payload["favorites"]} == {"fav-me"}
    assert {row["id"] for row in payload["price_alerts"]} == {"alert-me"}
    assert {row["id"] for row in payload["watchlist"]} == {"watch-me"}
    assert {row["id"] for row in payload["marketplace_items"]} == {"listing-me"}
    assert {row["id"] for row in payload["smart_reels"]} == {"reel-me", "reel-other-cloud"}
    assert {row["id"] for row in payload["ai_usage_logs"]} == {"ai-1"}
    message_ids = {row["id"] for row in payload["messages"]}
    assert "msg-mine" in message_ids
    assert "msg-other" in message_ids
    assert "legacy-mine" in message_ids
    assert payload["user_streaks"]["mystery_box_streak"] == 3


def test_export_and_delete_routes_return_json(client, monkeypatch):
    database = MemoryDb()
    _seed_account(database)
    _install(monkeypatch, database)
    app.dependency_overrides[require_active_user] = lambda: {"uid": "me", "email": "ana@example.com", "name": "Ana"}

    exported = client.get("/api/account/export")
    assert exported.status_code == 200
    assert "application/json" in exported.headers["content-type"]
    body = exported.json()
    assert body["success"] is True
    assert body["data"]["uid"] == "me"
    assert body["data"]["profile"]["email"] == "ana@example.com"
    assert "fcmToken" not in body["data"]["profile"]

    app.dependency_overrides[require_recent_user] = lambda: {"uid": "me"}
    deleted = client.post("/api/account/delete")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["authDeleted"] is True
    assert deleted.json()["data"]["ok"] is True


def test_delete_route_stays_retryable_when_firestore_fails(client, monkeypatch):
    database = MemoryDb()
    _put(database, "users", "me", {"display_name": "Ana"})
    _put(database, "ai_usage_logs", "ai-1", {"uid": "me"})
    database.fail_queries.add("ai_usage_logs")
    _install(monkeypatch, database)
    app.dependency_overrides[require_recent_user] = lambda: {"uid": "me", "email": "", "name": ""}

    response = client.post("/api/account/delete")

    assert response.status_code == 503
    assert response.json()["success"] is False


def test_missing_auth_user_counts_as_deleted(monkeypatch):
    from firebase_admin import auth as firebase_auth

    def missing(_uid):
        raise firebase_auth.UserNotFoundError("not found")

    monkeypatch.setattr(firebase_auth, "delete_user", missing)
    assert account_service._delete_auth_user("me") == "absent"


def test_cloudinary_destroy_treats_missing_asset_as_deleted(monkeypatch):
    monkeypatch.setenv("CLOUDINARY_CLOUD_NAME", "ofertix")
    monkeypatch.setenv("CLOUDINARY_API_KEY", "key")
    monkeypatch.setenv("CLOUDINARY_API_SECRET", "secret")
    import cloudinary.uploader as uploader

    seen = []

    def destroy(public_id, resource_type="image", invalidate=False):
        seen.append((public_id, resource_type, invalidate))
        return {"result": "not found"}

    monkeypatch.setattr(uploader, "destroy", destroy)
    result = account_service._destroy_cloudinary([("ofertix/marketplace/img_a", "image")])
    assert result == {"deleted": 1, "errors": 0, "configured": True}
    assert seen == [("ofertix/marketplace/img_a", "image", True)]


@pytest.mark.parametrize("auth_time, expected", [
    (1900, 200), (1699, 403), (None, 403), (2031, 403), (True, 403),
])
def test_delete_requires_recent_verified_credentials(client, monkeypatch, auth_time, expected):
    from core import auth
    from routes import account

    monkeypatch.setattr(auth.time, "time", lambda: 2000)
    def verify(token, *, check_revoked):
        assert token == "test-token"
        assert check_revoked is True
        return {"uid": "me", "auth_time": auth_time}
    monkeypatch.setattr(auth.firebase_auth, "verify_id_token", verify)
    calls = []
    def purge(uid):
        calls.append(uid)
        return {"ok": True, "authDeleted": True}
    monkeypatch.setattr(account, "delete_account", purge)

    response = client.post("/api/account/delete", headers={"Authorization": "Bearer test-token"})
    assert response.status_code == expected
    assert calls == (["me"] if expected == 200 else [])


def test_delete_refuses_rejected_credentials_without_writes(client, monkeypatch):
    from core import auth
    from routes import account

    def reject(*args, **kwargs):
        raise ValueError("Invalid token")
    monkeypatch.setattr(auth.firebase_auth, "verify_id_token", reject)
    monkeypatch.setattr(account, "delete_account", lambda _: pytest.fail("must not delete"))
    response = client.post("/api/account/delete", headers={"Authorization": "Bearer expired-token"})
    assert response.status_code == 401
