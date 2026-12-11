from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import scan

CODE = "036000291452"
REFERENCE = {"name": "Recognized product", "source": "Open Products Facts"}


def test_exact_barcode_never_matches_numeric_sku_other_variant_or_wrong_market(monkeypatch):
    item = {
        "name": "Verified offer", "store": "Retailer", "source": "impact_api",
        "countryCode": "es", "currency": "EUR", "newPrice": 15, "status": "active", "visibleToUsers": True,
        "image": "https://example.com/image.jpg", "affiliateUrl": "https://example.com/offer",
    }
    rows = {
        "correct": {**item, "upc": int(CODE)},
        "sku-only": {**item, "sku": CODE},
        "other-variant": {**item, "gtin": "3017620422003", "upc": CODE},
        "other-market": {**item, "countryCode": "us", "upc": CODE},
    }

    class Query:
        def where(self, field, operation, values):
            assert field in scan._GTIN_FIELDS and operation == "in"
            hits = [
                SimpleNamespace(id=key, to_dict=lambda row=row: row)
                for key, row in rows.items() if row.get(field) in values
            ]
            return SimpleNamespace(limit=lambda n: SimpleNamespace(stream=lambda **_: hits[:n]))

    monkeypatch.setattr(scan, "db", SimpleNamespace(collection=lambda _: Query()))
    monkeypatch.setattr(scan, "load_catalog_config", lambda: {})
    monkeypatch.setattr(scan, "evaluate_public_product", lambda *_: {"visible": True})
    upstream = Mock(return_value=REFERENCE)
    monkeypatch.setattr(scan, "lookup_barcode", upstream)
    app = FastAPI()
    app.include_router(scan.router)
    with TestClient(app) as client:
        response = client.post("/api/scan/product", json={"code": "٠٣٦٠٠٠٢٩١٤٥٢", "countryCode": "es"})
        assert response.status_code == 200 and response.json()["catalogAvailable"]
        assert [p["id"] for p in response.json()["products"]] == ["correct"]
        upstream.assert_not_called()
        assert client.post("/api/scan/product", json={"code": "036000291453"}).status_code == 422
        upstream.assert_not_called()


def test_reference_does_not_claim_merchant_catalog_was_checked_during_an_outage(monkeypatch):
    def unavailable(*_):
        raise RuntimeError("offline catalog")

    monkeypatch.setattr(scan, "_catalog_lookup", unavailable)
    upstream = Mock(return_value=REFERENCE)
    monkeypatch.setattr(scan, "lookup_barcode", upstream)
    app = FastAPI()
    app.include_router(scan.router)
    with TestClient(app) as client:
        response = client.post("/api/scan/product", json={"code": CODE, "countryCode": "es"})
        assert response.status_code == 200
        assert response.json()["reference"]["name"] == "Recognized product"
        assert not response.json()["catalogAvailable"]
        assert response.json()["products"] == []
        upstream.return_value = None
        assert client.post("/api/scan/product", json={"code": CODE}).status_code == 503
