from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import scan


def test_catalog_scan_uses_exact_padded_gtin_and_the_market_policy(monkeypatch):
    docs = [
        {"id": "usd", "gtin": "0036000291452", "currency": "USD"},
        {"id": "eur", "gtin": "0036000291452", "currency": "EUR"},
        {"id": "similar", "gtin": "0036000291453", "currency": "EUR"},
        {"id": "name-only", "name": "036000291452", "currency": "EUR"},
    ]
    monkeypatch.setattr(scan, "db", object())
    monkeypatch.setattr(scan, "search_index", lambda _: docs)
    monkeypatch.setattr(scan, "load_catalog_config", lambda: {})
    def public_for_market(rows, market, _config):
        assert market == "es"
        return [r for r in rows if r["currency"] == "EUR"]
    monkeypatch.setattr(scan, "_prepare_search_candidates", public_for_market)
    monkeypatch.setattr(scan, "_direct_identifier_rows", lambda _: [])
    assert [r["id"] for r in scan._catalog_matches("036000291452", "es")] == ["eur"]


def test_exact_barcode_lookup_falls_back_to_direct_catalog_index(monkeypatch):
    monkeypatch.setattr(scan, "db", object())
    monkeypatch.setattr(scan, "search_index", lambda _: [])
    monkeypatch.setattr(scan, "load_catalog_config", lambda: {})
    monkeypatch.setattr(scan, "_prepare_search_candidates", lambda rows, *_: rows)
    monkeypatch.setattr(scan, "_direct_identifier_rows", lambda _: [
        {"id": "late-in-feed", "ean": "3017620422003"},
        {"id": "different", "ean": "3017620422004"},
    ])
    assert [r["id"] for r in scan._catalog_matches("3017620422003", "es")] == ["late-in-feed"]


def test_food_database_identification_is_not_a_zero_price_offer(monkeypatch):
    monkeypatch.setattr(scan, "db", object())
    monkeypatch.setattr(scan, "_catalog_matches", lambda *_: [])
    monkeypatch.setattr(scan, "lookup_barcode", lambda _: {"name": "Food item", "newPrice": 0})
    app = FastAPI()
    app.include_router(scan.router)
    with TestClient(app) as client:
        response = client.post("/api/scan/product", json={"code": "٣٠١٧٦٢٠٤٢٢٠٠٣", "countryCode": "es"})
    assert response.status_code == 200
    data = response.json()
    assert data["code"] == "3017620422003"
    assert data["products"] == []
    assert data["reference"]["name"] == "Food item"
    assert "newPrice" not in data["reference"]


def test_unavailable_catalog_is_not_reported_as_no_matches(monkeypatch):
    monkeypatch.setattr(scan, "db", None)
    monkeypatch.setattr(scan, "lookup_barcode", lambda _: None)
    app = FastAPI()
    app.include_router(scan.router)
    with TestClient(app) as client:
        response = client.post("/api/scan/product", json={"code": "3017620422003"})
    assert response.status_code == 503
    assert response.json()["code"] == "SCAN_CATALOG_UNAVAILABLE"


def test_public_reference_remains_usable_without_catalog(monkeypatch):
    monkeypatch.setattr(scan, "db", None)
    monkeypatch.setattr(scan, "lookup_barcode", lambda _: {
        "name": "Dimmer switch", "source": "Open Products Facts",
        "sourceUrl": "https://world.openproductsfacts.org/product/8719514274617",
        "newPrice": 1.99,
    })
    app = FastAPI()
    app.include_router(scan.router)
    with TestClient(app) as client:
        response = client.post("/api/scan/product", json={"code": "8719514274617", "countryCode": "es"})
    assert response.status_code == 200
    data = response.json()
    assert data["catalogAvailable"] is False
    assert data["products"] == []
    assert data["reference"]["name"] == "Dimmer switch"
    assert "newPrice" not in data["reference"]
