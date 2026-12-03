"""Banner admin routes and the public active list."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from core.auth import optional_user, require_admin
from main import app
from services.banner_ad_service import is_live_banner, prepare_banner


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_prepare_banner_rejects_private_and_keeps_aliases():
    stored = prepare_banner(
        {
            "title": "Spring sale",
            "trackingLink": "https://example.com/out",
            "placement": "home_top",
            "countryCode": "ES",
            "priority": 20,
        },
        creating=True,
    )
    assert stored["trackingUrl"] == "https://example.com/out"
    assert stored["trackingLink"] == stored["trackingUrl"]
    assert stored["countryCode"] == "es"
    assert stored["isActive"] is True

    with pytest.raises(HTTPException) as private:
        prepare_banner({"title": "Bad", "trackingUrl": "http://127.0.0.1/ad"}, creating=True)
    assert private.value.status_code == 422

    with pytest.raises(HTTPException):
        prepare_banner({"title": "Bad", "trackingUrl": "https://example.com", "type": "video"}, creating=True)


def test_live_banner_respects_schedule_country_and_active():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    live = {
        "isActive": True,
        "placement": "home_top",
        "countryCode": "global",
        "startAt": (now - timedelta(days=1)).isoformat(),
        "endAt": (now + timedelta(days=1)).isoformat(),
    }
    assert is_live_banner(live, now=now, placement="home_top", country="es")
    assert not is_live_banner({**live, "isActive": False}, now=now)
    assert not is_live_banner({**live, "countryCode": "fr"}, now=now, country="es")
    assert not is_live_banner(
        {**live, "startAt": (now + timedelta(hours=1)).isoformat()},
        now=now,
    )


class FakeDoc:
    def __init__(self, store, doc_id):
        self.store = store
        self.id = doc_id

    @property
    def exists(self):
        return self.id in self.store

    def to_dict(self):
        return dict(self.store.get(self.id) or {})

    def get(self):
        return self

    def set(self, data, merge=False):
        if merge and self.id in self.store:
            self.store[self.id].update(data)
        else:
            self.store[self.id] = dict(data)

    def delete(self):
        self.store.pop(self.id, None)


class FakeQuery:
    def __init__(self, store, items):
        self.store = store
        self.items = items

    def where(self, field, op, value):
        matched = [doc_id for doc_id in self.items if self.store[doc_id].get(field) == value]
        return FakeQuery(self.store, matched)

    def limit(self, _count):
        return self

    def stream(self):
        return [FakeDoc(self.store, doc_id) for doc_id in self.items]


class FakeCollection:
    def __init__(self):
        self.store = {}

    def document(self, doc_id):
        return FakeDoc(self.store, doc_id)

    def where(self, field, op, value):
        return FakeQuery(self.store, list(self.store)).where(field, op, value)

    def limit(self, _count):
        return FakeQuery(self.store, list(self.store))


def test_admin_and_public_banner_routes(client, monkeypatch):
    collection = FakeCollection()

    class FakeDb:
        def collection(self, name):
            assert name == "ads"
            return collection

    monkeypatch.setattr("services.banner_ad_service.db", FakeDb())
    app.dependency_overrides[require_admin] = lambda: {"uid": "admin", "email": "a@b.c", "name": ""}

    missing = client.get("/admin/ads")
    assert missing.status_code == 200
    assert missing.json()["data"]["count"] == 0

    created = client.post(
        "/admin/ads",
        json={
            "title": "Home banner",
            "trackingUrl": "https://shop.example/deal",
            "placement": "home_top",
            "priority": 15,
            "countryCode": "es",
        },
    )
    assert created.status_code == 200
    ad_id = created.json()["data"]["id"]
    assert created.json()["data"]["trackingLink"].startswith("https://shop.example/")

    hidden = client.post(
        "/admin/ads",
        json={
            "title": "Paused",
            "trackingUrl": "https://shop.example/paused",
            "isActive": False,
        },
    )
    assert hidden.status_code == 200

    public = client.get("/ads/banners", params={"placement": "home_top", "country": "es"})
    assert public.status_code == 200
    titles = [item["title"] for item in public.json()["data"]["items"]]
    assert titles == ["Home banner"]

    updated = client.patch(f"/admin/ads/{ad_id}", json={"isActive": False})
    assert updated.status_code == 200
    assert updated.json()["data"]["isActive"] is False

    empty = client.get("/ads/banners")
    assert empty.json()["data"]["count"] == 0

    deleted = client.delete(f"/admin/ads/{ad_id}")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True
    assert client.patch(f"/admin/ads/{ad_id}", json={"title": "Gone"}).status_code == 404


def test_banner_admin_requires_admin(client):
    assert client.get("/admin/ads").status_code == 401
    assert client.post("/admin/ads", json={"title": "x", "trackingUrl": "https://example.com"}).status_code == 401


def test_owner_profile_catalog_includes_unpublished(client, monkeypatch):
    calls = []

    def sell_items(uid, limit=30, include_unpublished=False):
        calls.append(include_unpublished)
        if include_unpublished:
            return [{"id": "pending", "status": "pending"}]
        return [{"id": "approved", "status": "approved"}]

    def reels(uid, limit=30, include_unpublished=False):
        if include_unpublished:
            return []
        return []

    monkeypatch.setattr("routes.profiles.profile_service.get_sell_items", sell_items)
    monkeypatch.setattr("routes.profiles.profile_service.get_creator_reels", reels)

    guest = client.get("/profiles/seller-1/sell-items")
    assert guest.status_code == 200
    assert guest.json()["data"]["items"][0]["id"] == "approved"

    app.dependency_overrides[optional_user] = lambda: {"uid": "seller-1", "email": "", "name": ""}
    owner = client.get("/profiles/seller-1/sell-items")
    assert owner.json()["data"]["items"][0]["id"] == "pending"

    app.dependency_overrides[optional_user] = lambda: {"uid": "someone-else", "email": "", "name": ""}
    other = client.get("/profiles/seller-1/sell-items")
    assert other.json()["data"]["items"][0]["id"] == "approved"
    assert calls == [False, True, False]
