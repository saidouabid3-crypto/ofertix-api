from datetime import datetime, timedelta, timezone
from urllib.parse import quote
import base64
import gzip
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import home_feed, products, scan
from services import prodirect_spain_catalog as catalog
from services import staging_public_offers as preview


def raw_offer(gtin="3017620422003", variant="51570311856344", size="38"):
    direct = f"https://www.prodirectsport.es/products/example-academy?variant={variant}"
    return {
        "Unique Merchant SKU": variant, "Product Name": "Nike Academy botas",
        "Size": size, "Manufacturer": "Nike", "EAN": gtin, "UPC": "",
        "Currency": "EUR", "Stock Availability": "Y", "Condition": "New",
        "Current Price": "32.00", "Product URL": "https://prodirectsportes.pxf.io/c/example?u=" + quote(direct, safe=""),
        "Image URL": "https://cdn.shopify.com/s/files/1/0781/2900/4760/files/example.jpg?v=1796215140",
        "Shipping Rate": "",
    }


def snapshot(items, at=None):
    raw = json.dumps({"at": (at or datetime.now(timezone.utc)).isoformat(), "rows": items})
    return base64.b64encode(gzip.compress(raw.encode())).decode()


def test_keep_valid_variant_barcode_with_exact_price_and_do_not_invent_shipping():
    offer = raw_offer()
    item = catalog.compact_row(offer)
    row = catalog._render(item, datetime.now(timezone.utc).isoformat())
    assert row["name"].endswith("Talla 38")
    assert row["gtin"] == "03017620422003"
    assert row["newPrice"] == 32.0
    assert row["affiliateUrl"].endswith("variant=51570311856344")
    assert "shippingCost" not in row and row["priceAccuracy"] == "estimated"
    for patch in ({
        "Currency": "USD",
    }, {"EAN": "3017620422004"}, {"EAN": "", "UPC": ""},
        {"UPC": "036000291452"}, {"Stock Availability": "N"},
        {"Product URL": offer["Product URL"].replace("prodirectsportes.pxf.io", "example.net")}, {
        "Image URL": "https://www.prodirectsport.es/products/example.jpg",
    }):
        assert catalog.compact_row(offer | patch) is None


def test_snapshot_is_isolated_and_stale_feed_never_serves_price(monkeypatch):
    item = catalog.compact_row(raw_offer())
    monkeypatch.setenv(catalog.ENV_KEY, snapshot([item, item]))
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "ofertix-api.onrender.com")
    assert catalog.staging_rows() == []
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", catalog.STAGING_HOST)
    assert len(catalog.staging_rows()) == 1
    monkeypatch.setenv(catalog.ENV_KEY, snapshot([item], datetime.now(timezone.utc) - timedelta(days=4)))
    assert catalog.staging_rows() == []


def test_preview_shows_real_catalog_and_scans_only_exact_size(monkeypatch):
    a = catalog.compact_row(raw_offer())
    b = catalog.compact_row(raw_offer("036000291452", "51570311856345", "39"))
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", catalog.STAGING_HOST)
    monkeypatch.setenv(catalog.ENV_KEY, snapshot([a,b]))
    monkeypatch.setattr(preview, "_oppo_rows", lambda _: None)
    for module in (home_feed, products, scan):
        monkeypatch.setattr(module, "db", None)
    monkeypatch.setattr(scan, "lookup_barcode", lambda _: {"name": "External label"})
    app = FastAPI()
    for module in (home_feed, products, scan):
        app.include_router(module.router)
    with TestClient(app) as c:
        home = c.get("/home-feed?country=es&variant=PD1").json()
        assert {p["size"] for p in home["products"]} == {"38", "39"}
        scan_result = c.post("/api/scan/product", json={"countryCode":"es","code":"036000291452"}).json()
        assert len(scan_result["products"]) == 1
        assert scan_result["products"][0]["size"] == "39"
        unmatched = c.post("/api/scan/product", json={"countryCode":"es","code":"3017620422004"}).json()
        assert unmatched["products"] == []
        assert unmatched["reference"]["name"] == "External label"
        details = c.get("/product-detail/prodirect_es_51570311856345?country=es").json()
        assert details["product"]["size"] == "39"
        search = c.post("/api/products/search",json={"country":"es","query":"Nike Academy botas"}).json()
        assert len(search["products"]) == 2
