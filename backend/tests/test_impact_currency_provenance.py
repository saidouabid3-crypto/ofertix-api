from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import products, scan
from services.discovery_feed_service import build_discovery_feed
from services.public_product_service import (
    prepare_public_product, public_product_exclusion_reason,
)


def raw(pid, currency="EUR", **details):
    return {
        "id": pid, "name": "Bird Suet Feeder " + pid, "store": "Fixture",
        "source": "impact_api", "newPrice": 29.99,
        "image": "https://example.com/image.jpg",
        "affiliateUrl": "https://example.com/product/" + pid,
        "countryCode": "global", "isExplicitlyGlobal": True,
        "availableCountries": ["es", "us"], "visibleToUsers": True,
        "status": "active", "currency": currency, "gtin": "3017620422003",
        **details,
    }


BAD = raw(
    "impact_18359_54873175556437", campaignId="18359", store="Big Bat Box",
)
EU = raw("fixture-eur")
US = raw("fixture-us", "USD")


def test_missing_does_not_become_euros_and_conflicts_are_rejected():
    unrated = prepare_public_product(raw("missing", None), "es")
    assert unrated["currency"] is None
    assert public_product_exclusion_reason(unrated, "es") == "missing_or_conflicting_offer_currency"
    conflicting = prepare_public_product(raw("two", currencyCode="USD"), "es")
    for market in ("es", "us"):
        assert public_product_exclusion_reason(conflicting, market) == "missing_or_conflicting_offer_currency"


def test_known_bad_feed_hidden_even_when_legacy_row_lacks_campaign_field():
    old = {key: value for key, value in BAD.items() if key != "campaignId"}
    for market in ("es", "us"):
        for row in (BAD, old, {**old, "currency": "USD"}):
            prepared = prepare_public_product(row, market)
            assert public_product_exclusion_reason(prepared, market) == "merchant_currency_unverified"


def test_same_price_gate_on_home_listing_search_detail_and_scan(monkeypatch):
    from services import listing_snapshot

    wrong_storefront = raw(
        "unknown-storefront", countryCode="esx", country="esx", availableCountries=[],
    )
    hidden = raw("quarantined-active", trustStatus="quarantined")
    wrong_variant = raw(
        "impact_17189_shopify_US_15470145077484_67848071905516", "USD",
        store="Lumibricks",
    )
    missing_currency = raw("merchant-missing-currency", None, source="merchant_api")
    rows = [BAD, EU, US, wrong_storefront, hidden, wrong_variant, missing_currency]
    monkeypatch.setattr(listing_snapshot, "feed_window", lambda _: rows)
    monkeypatch.setattr(listing_snapshot, "memory_index", lambda: None)
    monkeypatch.setattr(listing_snapshot, "search_index", lambda _: rows)
    products.catalog_cache.clear()
    monkeypatch.setattr(products, "load_catalog_config", lambda: {})
    monkeypatch.setattr(products, "evaluate_public_product", lambda *_: {"visible": True, "rankScore": 50})
    db = Mock()
    monkeypatch.setattr(products, "db", db)
    monkeypatch.setattr(scan, "db", db)

    fake_docs = [SimpleNamespace(id=row["id"], exists=True, to_dict=lambda row=row: row)
                 for row in rows]
    db.collection.return_value.where.return_value.limit.return_value.stream.return_value = fake_docs
    docs_by_id = {doc.id: doc for doc in fake_docs}
    db.collection.return_value.document.side_effect = lambda product_id: SimpleNamespace(
        get=lambda: docs_by_id[product_id],
    )
    app = FastAPI()
    app.include_router(products.router)
    app.include_router(scan.router)
    with TestClient(app) as client:
        for market, expected in (("es", "fixture-eur"), ("us", "fixture-us")):
            home = build_discovery_feed(country=market, limit=40, day_seed="2026-12-11")
            listing = products._build_products_response(rows, {}, market, 40, 1, "", "")
            result = client.post("/api/products/search", json={"query": "bird suet feeder", "country": market})
            assert result.status_code == 200
            assert [p["id"] for p in result.json()["products"]] == [expected]
            for visible in (home["products"], listing["products"]):
                assert [p["id"] for p in visible] == [expected]
            for blocked in (BAD, wrong_variant, missing_currency):
                detail = client.get(f"/product-detail/{blocked['id']}?country={market}")
                assert detail.status_code == 404
            detail = client.get(f"/product-detail/{expected}?country={market}")
            assert detail.status_code == 200
            assert detail.json()["product"]["id"] == expected
            scanned = client.post("/api/scan/product", json={"code": BAD["gtin"], "countryCode": market})
            assert scanned.status_code == 200
            assert [p["id"] for p in scanned.json()["products"]] == [expected]


def test_catalog_snapshot_does_not_discard_currency_provenance():
    from services import listing_snapshot as snapshot

    item = raw("merchant-mismatch", merchantDefaultCurrency="USD", currency_code="EUR",
               catalogCurrency="EUR", priceCurrencySource="impact_item")
    lightweight = snapshot.slim_product(item)
    assert lightweight["merchantDefaultCurrency"] == "USD"
    assert lightweight["catalogCurrency"] == "EUR"
    assert lightweight["currency_code"] == "EUR"
    assert lightweight["priceCurrencySource"] == "impact_item"
    assert public_product_exclusion_reason(
        prepare_public_product(lightweight, "es"), "es"
    ) == "missing_or_conflicting_offer_currency"
    assert snapshot._product_items({"version": 1, "items": [lightweight]}) is None
    assert snapshot._product_items(
        {"version": snapshot.PRODUCT_SNAPSHOT_VERSION, "items": [lightweight]}
    ) == [lightweight]


def test_quarantined_or_currency_mismatched_offer_cannot_trigger_alerts(monkeypatch):
    import asyncio
    from services import price_alert_checker_service as alerts

    db = Mock()
    monkeypatch.setattr(alerts, "db", db)
    checker = alerts.PriceAlertCheckerService()
    get = db.collection.return_value.document.return_value.get
    assert asyncio.run(checker._resolve_latest_price(BAD["id"], "es", "EUR")) is None
    get.assert_not_called()
    get.return_value = SimpleNamespace(exists=True, to_dict=lambda: US)
    assert asyncio.run(checker._resolve_latest_price("fixture-us", "es", "EUR")) is None
    assert asyncio.run(checker._resolve_latest_price("fixture-us", "us", "USD")) == 29.99
    assert asyncio.run(checker._resolve_latest_price("fixture-us", "us", "EUR")) is None


def test_quarantined_existing_saved_item_is_preserved_without_wrong_price(monkeypatch):
    from services import saved_items_service as saved
    from services.price_alert_service import _public_alert

    db = Mock()
    monkeypatch.setattr(saved, "db", db)
    original = {"productId": BAD["id"], "name": BAD["name"], "newPrice": 29.99, "currency": "EUR"}
    listing = db.collection.return_value.where.return_value.limit.return_value.stream
    listing.return_value = [SimpleNamespace(id="saved-entry", to_dict=lambda: dict(original))]
    f = saved.list_favorites("fake")["items"][0]
    assert f["productId"] == BAD["id"]
    assert f["name"] == BAD["name"]
    assert f["newPrice"] is None and f["currency"] is None
    old_alert = _public_alert("alert", {**original, "currentPrice": 29.99})
    assert old_alert["currentPrice"] is None and not old_alert["active"]
    assert original["newPrice"] == 29.99
