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
    result = scan._exact_prodirect_offers("197593721396", "es")
    query.collection.return_value.where.assert_called_once_with("gtin", "==", "00197593721396")
    assert [offer["id"] for offer in result] == ["r0"]
    assert result[0]["size"] == "38"
    assert result[0]["currency"] == "EUR"
    assert scan._exact_prodirect_offers("197593721396", "fr") == []
    assert scan._exact_prodirect_offers("197593721391", "es") == []
    assert public_product_exclusion_reason(_row(feedUpdatedAt=old), "es") == "stale_prodirect_feed"
