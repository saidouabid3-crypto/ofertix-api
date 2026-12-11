"""Moderation and feed regressions using in-memory documents only."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from repositories import admin_repository as admin_module
from repositories.smart_reel_repository import SmartReelRepository
from schemas.smart_reel_schema import SmartReelCreate
from services import smart_reel_service as reel_module
from services.reel_visibility import is_public_feed_reel
from services.ttl_cache import public_cache


class MemoryReels:
    id = "smart_reels"

    def __init__(self):
        self.rows = {}

    def collection(self, name):
        assert name == self.id
        return self

    def document(self, key):
        store = self.rows
        return SimpleNamespace(
            set=lambda value: store.__setitem__(key, dict(value)),
            update=lambda value: store[key].update(value),
            get=lambda: self.snapshot(key)
        )

    def snapshot(self, key):
        value = self.rows.get(key)
        captured = None if value is None else dict(value)
        return SimpleNamespace(id=key, exists=captured is not None, to_dict=lambda: captured)

    def where(self, field, op, expected):
        assert (field, op, expected) == ("status", "==", "approved")
        return self

    def limit(self, _limit):
        return self

    def stream(self):
        return iter([self.snapshot(k) for k, row in self.rows.items() if row.get("status") == "approved"])


def test_moderation_shows_real_reel_immediately_and_hides_it_again(monkeypatch):
    docs = MemoryReels()
    docs.rows["demo-1"] = {
        "id": "demo-1", "title": "Phone offer", "store": "A store", "creator_id": "author",
        "status": "pending", "visibleToUsers": False,
    }
    feed = SmartReelRepository.__new__(SmartReelRepository)
    feed.collection = docs
    admin = admin_module.AdminRepository()
    monkeypatch.setattr(admin_module, "db", docs)
    monkeypatch.setattr(admin, "_write_admin_log", Mock())
    public_cache.invalidate("reels_approved:")
    assert feed.list_feed()[0] == []  # prime the formerly stale empty cache
    admin.approve_reel("demo-1", "owner", "")
    assert docs.rows["demo-1"]["visibleToUsers"] is True
    assert [r["id"] for r in feed.list_feed()[0]] == ["demo-1"]
    admin.hide_reel("demo-1", "owner", "")
    assert docs.rows["demo-1"]["visibleToUsers"] is False
    assert feed.list_feed()[0] == []
    admin.restore_reel("demo-1", "owner", "")
    assert [r["id"] for r in feed.list_feed()[0]] == ["demo-1"]


def test_legacy_recovery_is_only_for_a_previous_explicit_approval():
    r = dict(title="Phone offer", status="approved", visibleToUsers=False)
    assert not is_public_feed_reel(r)
    r["adminModeratedAt"] = "2026-12-10T10:00:00+00:00"
    assert is_public_feed_reel(r)
    for override in [
        {"status": "pending"}, {"status": "rejected"}, {"status": "hidden"},
        {"status": "deleted"}, {"hiddenReason": "moderated"},
        {"deleted_at": "2026-12-11T00:00:00+00:00"}, {"publicationPolicy": "manual_moderation"},
        {"title": "demo"},
    ]:
        assert not is_public_feed_reel({**r, **override})


@pytest.mark.parametrize(("trusted", "host", "title", "expected"), [
    (True, "res.cloudinary.com", "Phone offer", "approved"),
    (False, "res.cloudinary.com", "Phone offer", "pending"),
    (True, "external.invalid", "Phone offer", "pending"),
    (True, "res.cloudinary.com", "vhjj", "pending"),
])
def test_creation_persists_consistent_visible_flag(monkeypatch, trusted, host, title, expected):
    service = reel_module.SmartReelService()
    monkeypatch.setattr(service, "_resolve_user_profile", lambda _: {
        "uid": "account", "name": "Creator", "photo_url": "",
    })
    monkeypatch.setattr(reel_module.smart_reel_repository, "create", lambda data: data)
    reel = service.create_reel(
        SmartReelCreate(title=title, store="A store", current_price=10,
                        video_url=f"https://{host}/store/video/upload/v1/offer.mp4"),
        {"uid": "account"}, verified_admin_upload=trusted,
    )
    assert reel["status"] == expected
    assert reel["visibleToUsers"] == (expected == "approved")


def test_upload_review_and_public_feed_through_real_api_routes(monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.auth import require_active_user, require_admin
    from routes import admin as admin_routes, smart_reels as reel_routes

    app = FastAPI()
    app.include_router(reel_routes.router)
    app.include_router(admin_routes.router)
    actor = {"uid": "seller"}
    app.dependency_overrides[require_active_user] = lambda: dict(actor)
    app.dependency_overrides[require_admin] = lambda: {"uid": "owner"}
    monkeypatch.setattr(reel_routes, "is_admin_user", AsyncMock(side_effect=lambda u: u["uid"] == "owner"))

    docs = MemoryReels()
    repo = SmartReelRepository.__new__(SmartReelRepository)
    repo.collection = docs
    monkeypatch.setattr(reel_module, "smart_reel_repository", repo)
    monkeypatch.setattr(reel_module.smart_reel_service, "_resolve_user_profile", lambda user: {
        "uid": user["uid"], "name": "Creator", "photo_url": "",
    })
    monkeypatch.setattr(reel_routes, "blocked_ids", lambda _: set())
    monkeypatch.setattr(
        reel_routes.cloudinary_upload_service, "upload_reel_video",
        lambda _: {"secure_url": "https://res.cloudinary.com/demo/video/upload/v1/test.mp4"},
    )
    monkeypatch.setattr(admin_module, "db", docs)
    monkeypatch.setattr(admin_module.AdminRepository, "_write_admin_log", Mock())
    public_cache.invalidate("reels_approved:")
    client = TestClient(app)

    def upload(title):
        result = client.post(
            "/smart-reels/upload", files={"video": ("clip.mp4", b"fixture", "video/mp4")},
            data={"title": title, "store": "Retailer", "current_price": 24.9},
        )
        assert result.status_code == 200, result.text
        return result.json()

    def feed_ids():
        result = client.get("/smart-reels/feed")
        assert result.status_code == 200, result.text
        return {r["id"] for r in result.json()["items"]}

    assert feed_ids() == set()
    regular = upload("Phone offer")
    assert regular["status"] == "pending" and feed_ids() == set()
    assert client.post(f"/admin/moderation/reels/{regular['id']}/approve", json={}).status_code == 200
    assert feed_ids() == {regular["id"]}
    actor["uid"] = "owner"
    automatic = upload("Speaker offer")
    assert automatic["status"] == "approved"
    assert feed_ids() == {regular["id"], automatic["id"]}
    assert client.post(f"/admin/moderation/reels/{regular['id']}/hide", json={}).status_code == 200
    assert feed_ids() == {automatic["id"]}


def test_admin_panel_uses_same_server_role_for_allowed_denied_and_guest(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core import auth
    from routes import setup

    monkeypatch.delenv("OFERTIX_ADMIN_EMAILS", raising=False)
    profiles = {
        "owner": {"role": "owner"},
        "customer": {"role": "member"},
    }
    fake_db = Mock()
    fake_db.collection.return_value.document.side_effect = lambda uid: SimpleNamespace(
        get=lambda: SimpleNamespace(exists=uid in profiles, to_dict=lambda: profiles.get(uid, {}))
    )
    monkeypatch.setattr(auth, "db", fake_db)
    monkeypatch.setattr(auth.firebase_auth, "verify_id_token", lambda token: {"uid": token})
    app = FastAPI()
    app.include_router(setup.router)
    with TestClient(app) as client:
        assert client.get("/setup/admin").status_code == 401
        assert client.get("/setup/admin", headers={"Authorization": "Bearer customer"}).status_code == 403
        response = client.get("/setup/admin", headers={"Authorization": "Bearer owner"})
        assert response.status_code == 200 and response.json()["ok"] is True
