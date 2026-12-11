from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from routes import scan
from services.public_product_service import public_product_exclusion_reason


def _row(**overrides):
    return {
        "source": "impact_api",
        "campaignId": "27940",
        "catalogId": "39300",
        "name": "Nike Academy",
        "store": "ProDirect Sport ES",
        "status": "active",
        "visibleToUsers": True,
        "gtin": "00197593721396",
        "size": "38",
        "currency": "EUR",
        "newPrice": 32,
        "image": "https://cdn.shopify.com/s/files/1/0781/2900/4760/files/asset.png",
        "country": "es",
        "countryCode": "es",
        "availableCountries": ["es"],
        "shipsTo": ["es"],
        "feedUpdatedAt": datetime.now(timezone.utc).isoformat(),
        **overrides,
    }


def test_exact_prodirect_barcode_only_has_fresh_euro_variant(monkeypatch):
    query = Mock()
    monkeypatch.setattr(scan, "db", query)
    old = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat()
    raw = [
        _row(),
        _row(feedUpdatedAt=old),
        _row(catalogId="different"),
        _row(currency="USD"),
        _row(visibleToUsers=False),
    ]
    stream = query.collection.return_value.where.return_value.limit.return_value.stream
    stream.return_value = [
        SimpleNamespace(id=f"r{i}", to_dict=lambda row=row: row)
        for i, row in enumerate(raw)
    ]
    monkeypatch.setattr(scan, "load_catalog_config", lambda: {})
    monkeypatch.setattr(scan, "evaluate_public_product", lambda *_: {"visible": True})
    result, available = scan._catalog_lookup("00197593721396", "es")
    assert available
    assert {call.args[0] for call in query.collection.return_value.where.call_args_list} == set(scan._GTIN_FIELDS)
    assert all(call.args[1] == "in" and "00197593721396" in call.args[2]
               for call in query.collection.return_value.where.call_args_list)
    assert [offer["id"] for offer in result] == ["r0"]
    assert result[0]["size"] == "38"
    assert result[0]["currency"] == "EUR"
    assert scan._catalog_lookup("00197593721396", "fr")[0] == []
    assert scan._catalog_lookup("03017620422003", "es")[0] == []
    assert public_product_exclusion_reason(_row(feedUpdatedAt=old), "es") == "stale_prodirect_feed"
