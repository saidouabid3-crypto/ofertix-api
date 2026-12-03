"""Signed-in user blocks and feed filtering."""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

os.environ.setdefault("FIREBASE_REQUIRED", "false")
os.environ["ENABLE_PRODUCT_SYNC_WORKER"] = "false"

from core.auth import require_active_user
from main import app
from services.block_service import hides_author


class _Store:
    def __init__(self):
        self.collections: dict[str, dict] = {}

    def collection(self, name):
        return _Collection(self.collections.setdefault(name, {}))


class _Collection:
    def __init__(self, data):
        self.data = data

    def document(self, doc_id):
        return _Ref(self.data, doc_id)

    def where(self, field, op, value):
        items = [
            (doc_id, row)
            for doc_id, row in self.data.items()
            if op == "==" and row.get(field) == value
        ]
        return _Query(self.data, items)


class _Query:
    def __init__(self, data, items):
        self.data = data
        self.items = items

    def limit(self, count):
        return _Query(self.data, self.items[:count])

    def stream(self):
        return [_Ref(self.data, doc_id) for doc_id, _ in self.items]


class _Ref:
    def __init__(self, data, doc_id):
        self._data = data
        self.id = doc_id

    @property
    def exists(self):
        return self.id in self._data

    def get(self):
        return self

    def to_dict(self):
        row = self._data.get(self.id)
        return dict(row) if row is not None else None

    def set(self, value, merge=False):
        if merge and self.id in self._data:
            self._data[self.id].update(value)
        else:
            self._data[self.id] = dict(value)

    def delete(self):
        self._data.pop(self.id, None)


def test_hides_reel_and_listing_authors():
    blocked = {"seller-9"}
    assert hides_author({"creator_id": "seller-9", "title": "Reel"}, blocked)
    assert hides_author({"sellerId": "seller-9", "title": "Listing"}, blocked)
    assert not hides_author({"creator_id": "seller-1"}, blocked)


def test_block_lifecycle_is_private(monkeypatch):
    monkeypatch.setattr("core.firebase.db", _Store())
    with TestClient(app) as client:
        assert client.get("/api/moderation/blocks").status_code == 401

    app.dependency_overrides[require_active_user] = lambda: {"uid": "alice", "email": "", "name": "Alice"}
    with TestClient(app) as client:
        created = client.post("/api/moderation/blocks", json={"userId": "bob", "reason": "reel"})
        assert created.status_code == 200
        body = created.json()["data"]
        assert body["created"] is True
        assert body["block"]["userId"] == "bob"
        assert body["block"]["blockerId"] == "alice"
        assert body["block"]["reason"] == "reel"

        again = client.post("/api/moderation/blocks", json={"userId": "bob"})
        assert again.json()["data"]["created"] is False

        listed = client.get("/api/moderation/blocks")
        assert listed.json()["data"]["count"] == 1

        one = client.get("/api/moderation/blocks/bob")
        assert one.status_code == 200
        assert one.json()["data"]["userId"] == "bob"

        self_block = client.post("/api/moderation/blocks", json={"userId": "alice"})
        assert self_block.status_code == 400

    app.dependency_overrides[require_active_user] = lambda: {"uid": "carol", "email": "", "name": ""}
    with TestClient(app) as client:
        hidden = client.get("/api/moderation/blocks/bob")
        assert hidden.status_code == 404
        cannot_delete = client.delete("/api/moderation/blocks/bob")
        assert cannot_delete.status_code == 404

    app.dependency_overrides[require_active_user] = lambda: {"uid": "alice", "email": "", "name": ""}
    with TestClient(app) as client:
        removed = client.delete("/api/moderation/blocks/bob")
        assert removed.status_code == 200
        assert removed.json()["data"]["deleted"] is True
        assert client.get("/api/moderation/blocks").json()["data"]["count"] == 0
    app.dependency_overrides.clear()


def test_reel_feed_hides_blocked_creator(monkeypatch):
    from core.auth import optional_user

    monkeypatch.setattr("core.firebase.db", _Store())
    monkeypatch.setattr(
        "routes.smart_reels.smart_reel_service.get_feed",
        lambda **kwargs: {
            "items": [
                {
                    "id": "r1",
                    "creator_id": "bob",
                    "title": "Hidden",
                    "store": "Shop",
                    "current_price": 10,
                    "thumbnail_url": "https://example.com/a.jpg",
                    "video_mp4_url": "https://example.com/a.mp4",
                    "created_at": "2026-12-03T00:00:00",
                },
                {
                    "id": "r2",
                    "creator_id": "sam",
                    "title": "Shown",
                    "store": "Shop",
                    "current_price": 12,
                    "thumbnail_url": "https://example.com/b.jpg",
                    "video_mp4_url": "https://example.com/b.mp4",
                    "created_at": "2026-12-03T00:00:00",
                },
            ],
            "next_cursor": None,
            "has_more": False,
        },
    )
    alice = lambda: {"uid": "alice", "email": "", "name": "Alice"}
    app.dependency_overrides[require_active_user] = alice
    app.dependency_overrides[optional_user] = alice
    with TestClient(app) as client:
        client.post("/api/moderation/blocks", json={"userId": "bob", "reason": "reel"})
        feed = client.get("/smart-reels/feed")
    app.dependency_overrides.clear()
    ids = [item["id"] for item in feed.json()["data"]["items"]]
    assert ids == ["r2"]
