"""Contract and safety tests for the endpoints the Flutter app calls.

These run without Firebase. Catalog routes must fail clearly, and public
writes must not trust client-supplied ownership or moderation state.
"""

from __future__ import annotations

import os

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

os.environ.setdefault("FIREBASE_REQUIRED", "false")
os.environ["ENABLE_PRODUCT_SYNC_WORKER"] = "false"

from core.auth import require_active_user
from main import app
from routes.events import _safe_payload
from routes.local_engine import LocalOfferPayload, LocalStorePayload, _LocalRepository
from routes.user_deals import list_user_deals
from schemas.coupon_schema import CouponCreate
from schemas.user_deal_schema import UserDealCreate


FLUTTER_PATHS = {
    "/products",
    "/product-detail/{product_id}",
    "/api/products/{product_id}/deal-verdict",
    "/api/products/search",
    "/api/ai/chat",
    "/api/ai/search",
    "/api/ai/search/stream",
    "/api/ai/recommendations",
    "/api/ai/analyze-product",
    "/api/ai/ask-before-buying",
    "/api/ai/daily-hunt",
    "/api/ai/card-verdict",
    "/ai-deal-brain/extract-url",
    "/ai-deal-brain/analyze-global",
    "/ai-deal-brain/analyze-url",
    "/ai-deal-brain/negotiate",
    "/ai/brain/analyze",
    "/ai/brain/history",
    "/home-feed",
    "/i18n/countries",
    "/i18n/languages",
    "/market/countries",
    "/market/resolve",
    "/marketplace/items",
    "/marketplace/upload-image",
    "/api/local/stores",
    "/api/local/stores/nearby",
    "/api/local/offers/nearby",
    "/api/local/offers/hot",
    "/api/merchant/stores",
    "/api/merchant/offers",
    "/events/{event_name}",
    "/ads/impression",
    "/ads/click",
    "/ads/revenue/estimate",
    "/community/vote",
    "/coupons",
    "/geo-alerts/nearby",
    "/mystery-box/today",
    "/user-deals",
    "/smart-reels/feed",
    "/smart-reels/upload",
    "/messages/inbox",
    "/messages/start",
    "/profiles/me",
    "/admin/dashboard",
    "/setup/public",
    "/api/scan/product",
    "/health",
}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_flutter_routes_are_registered():
    registered = {getattr(route, "path", None) for route in app.routes}
    missing = sorted(path for path in FLUTTER_PATHS if path not in registered)
    assert missing == []


def test_health_reports_runtime_dependencies(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    # Tests run without Firestore, so health is honest about it.
    assert body["data"]["status"] == "degraded"
    assert body["data"]["firestore"]["status"] == "not_configured"
    assert body["data"]["service"] == "ofertix-api"
    assert body["data"]["firebase"] == "not_configured"
    assert body["data"]["redis"] in {"memory", "connected"}


def test_i18n_and_market_match_the_app_envelope(client):
    countries = client.get("/i18n/countries")
    assert countries.status_code == 200
    payload = countries.json()
    assert payload["success"] is True
    assert payload["error"] is None
    codes = {item["code"] for item in payload["data"]["items"]}
    assert {"ES", "MA", "US"} <= codes

    languages = client.get("/i18n/languages")
    assert languages.status_code == 200
    language_codes = {item["code"] for item in languages.json()["data"]["items"]}
    assert "es" in language_codes

    resolved = client.get("/market/resolve", params={"country": "ma"})
    assert resolved.status_code == 200
    market = resolved.json()["data"]
    assert market["countryCode"] == "ma"


def test_catalog_without_firebase_is_a_clear_503(client):
    products = client.get("/products")
    assert products.status_code == 503
    assert products.json()["success"] is False

    detail = client.get("/product-detail/missing-product")
    assert detail.status_code == 503

    feed = client.get("/home-feed")
    assert feed.status_code == 503

    search = client.post("/api/products/search", json={"query": "phone", "country": "es"})
    assert search.status_code == 503


def test_product_search_rejects_oversized_input(client):
    response = client.post(
        "/api/products/search",
        json={"query": "x" * 500, "country": "es", "limit": 10},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False


def test_events_drop_secrets_and_trim_values():
    cleaned = _safe_payload(
        {
            "productId": "p1",
            "token": "super-secret",
            "store": "A" * 1000,
            "nested": {"password": "nope", "note": "ok"},
        }
    )
    assert cleaned["productId"] == "p1"
    assert "token" not in cleaned
    assert len(cleaned["store"]) == 300
    assert "password" not in cleaned["nested"]
    assert cleaned["nested"]["note"] == "ok"


def test_events_unknown_name_is_ignored(client):
    response = client.post("/events/not-a-real-event", json={"productId": "p1"})
    assert response.status_code == 200
    assert response.json()["data"]["ignored"] is True


def test_events_known_name_does_not_crash_without_firebase(client):
    response = client.post(
        "/events/offer-click",
        json={"productId": "p1", "store": "Example", "token": "hide-me"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["ok"] is True
    assert data["stored"] is False


def test_job_secret_is_required(client, monkeypatch):
    monkeypatch.delenv("JOB_SECRET", raising=False)
    missing = client.post("/api/jobs/check-price-alerts")
    assert missing.status_code == 503
    assert "JOB_SECRET" not in missing.text

    monkeypatch.setenv("JOB_SECRET", "correct-secret")
    rejected = client.post(
        "/api/jobs/check-price-alerts",
        headers={"X-Job-Secret": "wrong-secret"},
    )
    assert rejected.status_code == 401

    prefix = client.post(
        "/api/jobs/backfill-price-history",
        headers={"X-Job-Secret": "correct-secret-extra"},
    )
    assert prefix.status_code == 401


def test_ads_do_not_crash_without_firebase(client):
    impression = client.post("/ads/impression", json={"slot": "home_banner_top"})
    assert impression.status_code == 200
    assert impression.json()["data"]["stored"] is False

    weird = client.post("/ads/click", json={"slot": "<script>alert(1)</script>"})
    assert weird.status_code == 200
    assert weird.json()["data"]["slot"] == "unknown"

    estimate = client.get(
        "/ads/revenue/estimate",
        params={"slot": "feed_native", "impressions": 2000, "rpm": -5},
    )
    assert estimate.status_code == 200
    assert estimate.json()["data"]["rpm"] == 0


def test_coupon_and_deal_urls_must_be_http():
    with pytest.raises(ValidationError):
        CouponCreate(
            title="Summer",
            code="SAVE10",
            store="Shop",
            source_url="javascript:alert(1)",
        )

    created = CouponCreate(title="Summer", code="SAVE10", store="Shop", source_url=None)
    assert created.source_url is None

    with pytest.raises(ValidationError):
        UserDealCreate(
            title="Cheap phone",
            store="Shop",
            current_price=10,
            media_url="javascript:alert(1)",
        )


def test_public_user_deals_are_approved_only(monkeypatch):
    captured = {}

    def fake_list(**kwargs):
        captured.update(kwargs)
        return {"items": []}

    monkeypatch.setattr("routes.user_deals.user_deal_service.list", fake_list)

    import asyncio

    result = asyncio.run(
        list_user_deals(country=None, city=None, status=None, limit=20, current_user=None)
    )
    assert result == {"items": []}
    assert captured["status"] == "approved"

    with pytest.raises(HTTPException) as pending:
        asyncio.run(
            list_user_deals(
                country=None,
                city=None,
                status="pending",
                limit=20,
                current_user=None,
            )
        )
    assert pending.value.status_code == 401


def test_nearby_local_search_is_not_locked_to_spain():
    repository = _LocalRepository()
    repository._db = None
    repository._stores.clear()
    repository._offers.clear()
    repository._stores["casablanca"] = {
        "id": "casablanca",
        "name": "Souk",
        "country_code": "ma",
        "latitude": 33.5731,
        "longitude": -7.5898,
        "active": True,
        "category": "general",
    }
    repository._stores["madrid"] = {
        "id": "madrid",
        "name": "Madrid shop",
        "country_code": "es",
        "latitude": 40.4168,
        "longitude": -3.7038,
        "active": True,
        "category": "general",
    }

    nearby = repository.nearby_stores(
        lat=33.57,
        lng=-7.59,
        radius_km=20,
        category=None,
        limit=10,
    )
    assert [item["id"] for item in nearby] == ["casablanca"]


def test_merchant_cannot_take_over_or_self_feature_a_store():
    repository = _LocalRepository()
    repository._db = None
    repository._stores.clear()

    created = repository.save_store(
        LocalStorePayload(name="Shop", verified=True, featured=True),
        "owner-1",
    )
    assert created["merchant_id"] == "owner-1"
    assert created["verified"] is False
    assert created["featured"] is False

    with pytest.raises(HTTPException) as denied:
        repository.save_store(
            LocalStorePayload(id=created["id"], name="Hijacked", verified=True),
            "attacker",
        )
    assert denied.value.status_code == 403
    assert repository._stores[created["id"]]["name"] == "Shop"


def test_merchant_offer_cannot_publish_itself_or_overwrite_another():
    repository = _LocalRepository()
    repository._db = None
    repository._offers.clear()

    created = repository.save_offer(
        LocalOfferPayload(title="Bread", new_price=1, old_price=2, status="active"),
        "owner-1",
    )
    assert created["status"] == "pending"
    assert created["discount_percent"] == 50

    with pytest.raises(HTTPException) as denied:
        repository.save_offer(
            LocalOfferPayload(id=created["id"], title="Stolen", new_price=1),
            "attacker",
        )
    assert denied.value.status_code == 403

    with pytest.raises(HTTPException) as missing:
        repository.click_offer(created["id"])
    assert missing.value.status_code == 404


def test_merchant_lists_require_a_user(client):
    stores = client.get("/api/merchant/stores")
    offers = client.get("/api/merchant/offers")
    assert stores.status_code == 401
    assert offers.status_code == 401

    app.dependency_overrides[require_active_user] = lambda: {
        "uid": "merchant-1",
        "email": "merchant@example.com",
        "name": "Merchant",
    }
    created = client.post("/api/merchant/stores", json={"name": "My shop", "verified": True})
    assert created.status_code == 200
    store = created.json()["data"]["store"]
    assert store["verified"] is False
    assert store["merchant_id"] == "merchant-1"
