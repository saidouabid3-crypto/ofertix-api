from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import home_feed, products, scan
from services import staging_public_offers as preview


def offer():
    return {
        "id": "impact_38996_5011100430", "name": "OPPO Reno 13 Pro",
        "store": "OPPO", "source": "impact_api",
        "priceSource": "feed", "priceScale": "major", "priceConfidence": "confirmed",
        "currency": "EUR", "currencyCode": "EUR", "countryCode": "es",
        "availableCountries": ["es"], "status": "active", "visibleToUsers": True,
        "publicVisible": True, "isExpired": False, "admissionStatus": "approved",
        "affiliateUrl": "https://oppoes.pxf.io/c/example?u=https%3A%2F%2Fwww.oppo.com%2Fes%2Fproduct%2Freno%3Fsku%3D5011100430",
        "newPrice": 599, "oldPrice": 999, "discount": 40,
        "image": "https://opsg-imgcdn-eu.heytapimg.com/epb/sku/renopic.png",
        "mainImage": "https://opsg-imgcdn-eu.heytapimg.com/epb/sku/renopic.png",
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "trustStatus": "trusted", "qualityScore": 85, "qualityFlags": [],
        "riskLevel": "low", "categoryGroup": "electronics", "categoryConfidence": 0.9,
    }


@pytest.mark.parametrize("change", [
    {"currencyCode": "USD"}, {"currency": "", "currencyCode": ""},
    {"availableCountries": ["us"]}, {"newPrice": float("inf")}, {"newPrice": 59900},
    {"priceScale": "minor"}, {"pricePeriod": "monthly"},
    {"affiliateUrl": "https://not-oppo.com"},
    {"affiliateUrl": "https://oppoes.pxf.io/c/example?u=https%3A%2F%2Fwww.oppo.com%2Fes%2Fproduct%2Freno%3Fsku%3D5011100431"},
    {"updatedAt": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()},
    {"isExpired": True}, {"name": None, "store": "Unverified store"},
])
def test_untrusted_or_stale_listing_is_rejected(change):
    assert preview._trusted_row(offer() | change, datetime.now(timezone.utc)) is None


def test_staging_catalog_is_bounded_and_shared_without_sending_user_input(monkeypatch):
    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME", raising=False)
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(200, json={"products": [offer(), offer() | {"newPrice": 59900}]},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(preview.httpx, "get", get)
    for name in ("_next_poll", "_snapshot_time"):
        monkeypatch.setattr(preview, name, 0)
    monkeypatch.setattr(preview, "_cached", None)
    assert preview.rows_for_market("es") is None
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "ofertix-api.onrender.com")
    assert preview.rows_for_market("es") is None
    assert calls == []
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", preview._STAGING_HOST)
    assert preview.rows_for_market("us") == []
    result = preview.rows_for_market("es")
    assert len(result) == 1
    assert result[0]["newPrice"] == 599
    assert result[0]["oldPrice"] == 0
    assert result[0]["affiliateUrl"] == "https://www.oppo.com/es/product/reno?sku=5011100430"
    result[0]["newPrice"] = 1
    assert preview.rows_for_market("es")[0]["newPrice"] == 599
    assert len(calls) == 1
    assert calls[0][1]["params"] == {"country": "es", "store": "oppo", "limit": 40}
    assert calls[0][1]["follow_redirects"] is False


def test_guest_home_products_detail_search_and_scan_reuse_staging_catalog(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", preview._STAGING_HOST)
    row = preview._trusted_row(offer(), datetime.now(timezone.utc))
    monkeypatch.setattr(preview, "rows_for_market", lambda market: [row] if market == "es" else [])
    for module in (home_feed, products, scan):
        monkeypatch.setattr(module, "db", None)
    monkeypatch.setattr(scan, "lookup_barcode", lambda _: {"name": "Salsa De Ají"})
    app = FastAPI()
    for module in (home_feed, products, scan):
        app.include_router(module.router)
    with TestClient(app) as client:
        for path in ("/products?country=es&category=electronics", "/home-feed?country=es&variant=T9"):
            res = client.get(path)
            assert res.status_code == 200
            assert res.json()["products"][0]["newPrice"] == 599
        res = client.get("/product-detail/impact_38996_5011100430?country=es")
        assert res.status_code == 200
        assert res.json()["product"]["currency"] == "EUR"
        exact_search = client.post("/api/products/search", json={"country": "es", "query": "OPPO Reno 13 Pro"})
        assert exact_search.json()["count"] == 1
        unrelated = client.post("/api/products/search", json={"country": "es", "query": "cafetera"})
        assert unrelated.json()["products"] == []
        unknown_offer = client.post("/api/scan/product", json={"countryCode": "es", "code": "3017620422003"}).json()
        assert unknown_offer["reference"]["name"] == "Salsa De Ají"
        assert unknown_offer["products"] == []
        assert unknown_offer["catalogAvailable"] is False
        row["gtin"] = "3017620422003"
        exact_offer = client.post("/api/scan/product", json={"countryCode": "es", "code": "3017620422003"}).json()
        assert exact_offer["products"][0]["newPrice"] == 599
        assert exact_offer["reference"] is None


def test_preview_replaces_html_image_with_exact_sku_asset(monkeypatch):
    photo = "https://opsg-imgcdn-eu.heytapimg.com/epb/202512/17/hBznCMXocTrSsCZA.png"
    row = offer()
    row["image"] = row["mainImage"] = "https://www.oppo.com/es/product/reno?sku=5011100430"
    monkeypatch.setattr(preview, "_reviewed_photos", lambda: {"5011100430": photo})
    accepted = preview._trusted_row(row, datetime.now(timezone.utc))
    assert accepted["images"] == [photo]
    assert accepted["image"] == accepted["mainImage"] == photo
    monkeypatch.setattr(preview, "_reviewed_photos", lambda: {"5011100431": photo})
    assert preview._trusted_row(row, datetime.now(timezone.utc)) is None


@pytest.mark.parametrize("value", [
    "https://www.oppo.com/es/product/test.png",
    "https://opsg-imgcdn-eu.heytapimg.com.evil.example/epb/test.png",
    "http://opsg-imgcdn-eu.heytapimg.com/epb/test.png",
    "https://opsg-imgcdn-eu.heytapimg.com/epb/test.html",
])
def test_preview_rejects_non_asset_urls(value):
    assert preview._oppo_image(value) is None
