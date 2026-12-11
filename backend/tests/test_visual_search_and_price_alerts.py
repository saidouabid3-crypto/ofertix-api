"""Photo search and signed-in price alerts."""

from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("FIREBASE_REQUIRED", "false")
os.environ["ENABLE_PRODUCT_SYNC_WORKER"] = "false"

from core.auth import require_active_user
from main import app
from services.price_alert_checker_service import PriceAlertCheckerService
from services.visual_search_service import parse_vision_payload, validate_product_photo


JPEG = b"\xff\xd8\xff" + b"\x00" * 32
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class _Store:
    def __init__(self):
        self.collections: dict[str, dict] = {}

    def collection(self, name):
        return _Collection(self.collections.setdefault(name, {}))


class _Collection:
    def __init__(self, data):
        self.data = data

    def document(self, doc_id=None):
        return _Ref(self.data, doc_id or f"auto-{len(self.data) + 1}")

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
        self.reference = self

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


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_photo_must_match_its_type():
    assert validate_product_photo(JPEG, "image/jpeg") == "image/jpeg"
    with pytest.raises(Exception) as bad_type:
        validate_product_photo(b"hello", "text/plain")
    assert bad_type.value.status_code == 400
    with pytest.raises(Exception) as mismatch:
        validate_product_photo(PNG, "image/jpeg")
    assert mismatch.value.status_code == 400


def test_vision_payload_builds_a_search_query():
    parsed = parse_vision_payload(
        '```json\n{"brand":"Samsung","name":"Galaxy S24","category":"phones"}\n```'
    )
    assert parsed["query"] == "Samsung Galaxy S24 phones"
    assert parsed["brand"] == "Samsung"


def test_visual_search_without_catalog_is_503(client):
    response = client.post(
        "/api/visual-search",
        files={"image": ("phone.jpg", JPEG, "image/jpeg")},
        data={"country": "es"},
    )
    assert response.status_code == 503
    assert "Catalog" in response.json()["error"]


def test_visual_search_without_vision_key_does_not_use_quota(client, monkeypatch):
    monkeypatch.setattr("routes.visual_search.db", object())
    called = {"quota": 0}

    async def quota(*args, **kwargs):
        called["quota"] += 1

    monkeypatch.setattr("routes.visual_search.vision_is_ready", lambda: False)
    monkeypatch.setattr("routes.visual_search.enforce_ai_rate_limit", quota)

    response = client.post(
        "/api/visual-search",
        files={"image": ("phone.jpg", JPEG, "image/jpeg")},
        headers={"X-Device-Id": "visual-no-key"},
    )
    assert response.status_code == 503
    assert "not configured" in response.json()["error"]
    assert called["quota"] == 0


def test_visual_search_rejects_a_huge_photo(client, monkeypatch):
    monkeypatch.setattr("routes.visual_search.db", object())
    blob = b"\xff\xd8\xff" + b"x" * (5 * 1024 * 1024)
    response = client.post(
        "/api/visual-search",
        files={"image": ("big.jpg", blob, "image/jpeg")},
    )
    assert response.status_code == 400
    assert "5 MB" in response.json()["error"]


def test_visual_search_returns_catalog_matches(client, monkeypatch):
    monkeypatch.setattr("routes.visual_search.db", object())
    monkeypatch.setattr("routes.visual_search.vision_is_ready", lambda: True)

    async def identify(content, mime):
        return {"query": "wireless charger", "brand": "Acme", "name": "Charger", "category": "electronics"}

    async def match(*, query, country, limit):
        assert query == "wireless charger"
        assert country == "ma"
        return {
            "country": "ma",
            "currency": "MAD",
            "count": 1,
            "products": [{"id": "p1", "name": "Wireless charger", "newPrice": 17.0}],
        }

    monkeypatch.setattr("routes.visual_search.identify_product", identify)
    monkeypatch.setattr("routes.visual_search.match_catalog", match)

    response = client.post(
        "/api/visual-search",
        files={"image": ("phone.jpg", JPEG, "image/jpeg")},
        data={"country": "ma", "limit": "5"},
        headers={"X-Device-Id": "visual-ok"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["query"] == "wireless charger"
    assert body["data"]["products"][0]["id"] == "p1"
    assert body["data"]["currency"] == "MAD"


def test_visual_search_hits_the_daily_limit(client, monkeypatch):
    monkeypatch.setattr("routes.visual_search.db", object())
    monkeypatch.setattr("routes.visual_search.vision_is_ready", lambda: True)
    monkeypatch.setattr("core.ai_rate_limit.FREE_AI_DAILY_LIMIT", 1)

    async def identify(content, mime):
        return {"query": "phone", "brand": "", "name": "phone", "category": ""}

    async def match(*, query, country, limit):
        return {"country": "es", "currency": "EUR", "count": 0, "products": []}

    monkeypatch.setattr("routes.visual_search.identify_product", identify)
    monkeypatch.setattr("routes.visual_search.match_catalog", match)

    first = client.post(
        "/api/visual-search",
        files={"image": ("phone.jpg", JPEG, "image/jpeg")},
        headers={"X-Device-Id": "visual-quota"},
    )
    second = client.post(
        "/api/visual-search",
        files={"image": ("phone.jpg", JPEG, "image/jpeg")},
        headers={"X-Device-Id": "visual-quota"},
    )
    assert first.status_code == 200
    assert second.status_code == 402


def test_price_alert_requires_a_signed_in_user(client):
    response = client.post("/api/price-alerts", json={"productId": "p1"})
    assert response.status_code == 401
    listed = client.get("/api/price-alerts")
    assert listed.status_code == 401


def test_price_alert_create_list_and_owner_delete(client, monkeypatch):
    store = _Store()
    store.collection("products").data["p1"] = {
        "name": "Wireless charger",
        "image": "https://example.com/charger.jpg",
        "store": "Example",
        "newPrice": 99,
        "currency": "EUR",
        "countryCode": "es",
    }
    monkeypatch.setattr("core.firebase.db", store)
    app.dependency_overrides[require_active_user] = lambda: {
        "uid": "user-1",
        "email": "user@example.com",
        "name": "User",
    }

    created = client.post(
        "/api/price-alerts",
        json={"productId": "p1", "countryCode": "es", "currency": "EUR"},
    )
    assert created.status_code == 200
    alert = created.json()["data"]["alert"]
    assert created.json()["data"]["created"] is True
    assert alert["userId"] == "user-1"
    assert alert["targetPrice"] is None
    assert alert["baselinePrice"] == 99
    assert alert["productName"] == "Wireless charger"

    updated = client.post(
        "/api/price-alerts",
        json={"productId": "p1", "targetPrice": 70, "currency": "EUR", "countryCode": "es"},
    )
    assert updated.json()["data"]["created"] is False
    assert updated.json()["data"]["alert"]["id"] == alert["id"]
    assert updated.json()["data"]["alert"]["targetPrice"] == 70

    listed = client.get("/api/price-alerts")
    assert listed.json()["data"]["count"] == 1

    app.dependency_overrides[require_active_user] = lambda: {"uid": "user-2", "email": "", "name": ""}
    stolen = client.delete(f"/api/price-alerts/{alert['id']}")
    assert stolen.status_code == 404

    app.dependency_overrides[require_active_user] = lambda: {"uid": "user-1", "email": "", "name": ""}
    deleted = client.delete(f"/api/price-alerts/{alert['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True
    assert client.get("/api/price-alerts").json()["data"]["count"] == 0


def test_missing_product_is_404(client, monkeypatch):
    monkeypatch.setattr("core.firebase.db", _Store())
    app.dependency_overrides[require_active_user] = lambda: {"uid": "user-1", "email": "", "name": ""}
    response = client.post("/api/price-alerts", json={"productId": "missing", "targetPrice": 10})
    assert response.status_code == 404


def _alert_doc(doc_id, **extra):
    data = {
        "userId": "user-1",
        "productId": "p1",
        "productName": "Charger",
        "currency": "EUR",
        "active": True,
        "triggered": False,
    }
    data.update(extra)

    class Doc:
        def __init__(self):
            self.id = doc_id
            self.data = data
            self.reference = self

        def to_dict(self):
            return self.data

        def update(self, payload):
            self.data.update(payload)

    return Doc()


def test_checker_sends_fcm_only_to_alert_owner_and_records_success(monkeypatch):
    monkeypatch.setattr("services.price_alert_checker_service.db", object())
    service = PriceAlertCheckerService()
    doc = _alert_doc("a1", targetPrice=80, currentPrice=99, baselinePrice=99)
    monkeypatch.setattr(service, "_fetch_active_alerts", lambda: [doc])

    async def latest(product_id, *_market_and_currency):
        return 70

    recorded = {}

    async def write(**kwargs):
        recorded.update(kwargs)
        return True

    async def fcm(**kwargs):
        assert kwargs["recipient_uid"] == "user-1"
        return 1

    monkeypatch.setattr(service, "_resolve_latest_price", latest)
    monkeypatch.setattr(service, "_write_notification_record", write)
    monkeypatch.setattr(
        "services.price_alert_checker_service.onesignal_service.is_configured",
        lambda: False,
    )
    monkeypatch.setattr(
        "services.price_alert_checker_service.push_notification_service.notify_price_drop",
        fcm,
    )

    result = asyncio.run(service.run())
    assert result["triggered"] == 1
    assert result["push"]["provider"] == "fcm"
    assert result["push"]["sent"] == 1
    assert recorded["push_sent"] is True
    assert result["push"]["recorded"] == 1
    assert doc.data["triggered"] is True
    assert recorded["target_price"] == 80
    assert recorded["latest_price"] == 70


def test_checker_triggers_a_drop_when_no_target_is_set(monkeypatch):
    monkeypatch.setattr("services.price_alert_checker_service.db", object())
    service = PriceAlertCheckerService()
    doc = _alert_doc("a2", currentPrice=99, baselinePrice=99)
    monkeypatch.setattr(service, "_fetch_active_alerts", lambda: [doc])

    async def latest(product_id, *_market_and_currency):
        return 90

    async def write(**kwargs):
        return True

    async def send(**kwargs):
        assert kwargs["user_id"] == "user-1"
        assert kwargs["data"]["type"] == "price_drop"
        assert kwargs["title"] == "Listed price alert"
        assert "Check the current price in the store" in kwargs["body"]
        assert "dropped" not in kwargs["body"]
        return True

    monkeypatch.setattr(service, "_resolve_latest_price", latest)
    monkeypatch.setattr(service, "_write_notification_record", write)
    monkeypatch.setattr(
        "services.price_alert_checker_service.onesignal_service.is_configured",
        lambda: True,
    )
    monkeypatch.setattr(
        "services.price_alert_checker_service.onesignal_service.send_to_user",
        send,
    )

    result = asyncio.run(service.run())
    assert result["triggered"] == 1
    assert result["push"]["provider"] == "onesignal"
    assert result["push"]["sent"] == 1
    assert doc.data["active"] is False


def test_checker_does_not_fire_when_price_is_still_above_target(monkeypatch):
    monkeypatch.setattr("services.price_alert_checker_service.db", object())
    service = PriceAlertCheckerService()
    doc = _alert_doc("a3", targetPrice=50, currentPrice=99, baselinePrice=99)
    monkeypatch.setattr(service, "_fetch_active_alerts", lambda: [doc])

    async def latest(product_id, *_market_and_currency):
        return 80

    monkeypatch.setattr(service, "_resolve_latest_price", latest)
    result = asyncio.run(service.run())
    assert result["triggered"] == 0
    assert doc.data.get("triggered") is not True
    assert doc.data["latestPrice"] == 80


def test_stored_price_cannot_fire_alert_when_live_offer_is_missing(monkeypatch):
    from unittest.mock import Mock

    mock_db = Mock()
    live_offer = mock_db.collection.return_value.document.return_value.get
    live_offer.return_value.exists = False
    monkeypatch.setattr("services.price_alert_checker_service.db", mock_db)
    service = PriceAlertCheckerService()
    doc = _alert_doc("stale-offer", targetPrice=80, currentPrice=70, baselinePrice=90, countryCode="es")
    monkeypatch.setattr(service, "_fetch_active_alerts", lambda: [doc])
    result = asyncio.run(service.run())
    assert result["skipped"] == 1
    assert result["triggered"] == 0
    assert doc.data.get("triggered") is not True
    assert doc.data["lastError"] == "could not resolve product price"


def test_resaving_alert_does_not_compare_an_old_currency_or_variant(client, monkeypatch):
    store = _Store()
    product = {
        "name": "Exact case", "image": "https://example.com/case.jpg",
        "store": "Merchant", "newPrice": 120, "currency": "EUR",
        "countryCode": "es", "size": "small", "visibleToUsers": True, "status": "active",
    }
    store.collection("products").data["p1"] = product
    monkeypatch.setattr("core.firebase.db", store)
    app.dependency_overrides[require_active_user] = lambda: {"uid": "user-1"}

    def save(country, currency):
        response = client.post(
            "/api/price-alerts",
            json={"productId": "p1", "countryCode": country, "currency": currency},
        )
        assert response.status_code == 200
        return response.json()["data"]["alert"]

    assert save("es", "EUR")["baselinePrice"] == 120
    product.update(countryCode="us", currency="USD", newPrice=100)
    assert save("us", "USD")["baselinePrice"] == 100
    product.update(newPrice=95)
    assert save("us", "USD")["baselinePrice"] == 100
    product.update(size="large", newPrice=90)
    assert save("us", "USD")["baselinePrice"] == 90
