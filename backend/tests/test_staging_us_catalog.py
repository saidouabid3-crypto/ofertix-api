import json
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import home_feed, products
from services import staging_public_offers as preview
from services import staging_us_catalog as us


def offer():
    return {
        "merchant": "lumibricks", "market": "us", "currency": "USD", "inStock": True,
        "variant": "44169431253228", "name": "Lumibricks Newsstand Building Blocks",
        "price": "34.99",
        "url": "https://www.lumibricks.com/products/newsstand?variant=44169431253228",
        "image": "https://cdn.shopify.com/s/files/1/0123/4567/files/sample.jpg",
    }


def setup(monkeypatch, rows, at=None):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", us.STAGING_HOST)
    monkeypatch.setenv(us.ENV_KEY, json.dumps({"at": (at or datetime.now(timezone.utc)).isoformat(), "rows": rows}))


def test_staging_catalog_accepts_name_only_but_rejects_bad_rows(monkeypatch):
    setup(monkeypatch, [
        offer(),
        offer() | {"gtin": "fake"},
        offer() | {"currency": "EUR"},
        offer() | {"market": "es"},
        offer() | {"inStock": False},
        offer() | {"url": "https://www.lumibricks.com/products/newsstand?variant=000000001"},
        offer() | {"image": "https://unrelated.example/image.jpg"},
        offer() | {"price": "NaN"},
    ])
    rows = us.staging_rows()
    assert len(rows) == 1
    assert "gtin" not in rows[0]
    assert rows[0]["currency"] == "USD"
    assert rows[0]["countryCode"] == "us"
    rows[0]["currency"] = "EUR"
    assert us.staging_rows()[0]["currency"] == "USD"
    setup(monkeypatch, [offer()], datetime.now(timezone.utc) - timedelta(days=2))
    assert us.staging_rows() == []
    setup(monkeypatch, [offer()])
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "ofertix-api.onrender.com")
    assert us.staging_rows() == []


def test_malformed_record_does_not_drop_the_whole_us_catalog(monkeypatch):
    setup(monkeypatch, [
        offer() | {"merchant": {"brand": "lumibricks"}},
        offer() | {"name": ["Unexpected title"]},
        offer(),
    ])
    rows = us.staging_rows()
    assert [row["id"] for row in rows] == ["impact_us_lumibricks_44169431253228"]
    assert rows[0]["name"] == offer()["name"]
    assert rows[0]["productUrl"] == offer()["url"]


def test_home_search_and_detail_isolate_us_from_spain(monkeypatch):
    setup(monkeypatch, [offer()])
    monkeypatch.setattr(preview, "_oppo_rows", lambda market: [])
    monkeypatch.setattr(preview, "staging_rows", lambda: [])
    monkeypatch.setattr(home_feed, "db", None)
    monkeypatch.setattr(products, "db", None)
    app = FastAPI()
    app.include_router(home_feed.router)
    app.include_router(products.router)
    with TestClient(app) as c:
        home = c.get("/home-feed?country=us&variant=USR")
        assert home.status_code == 200
        assert [x["name"] for x in home.json()["products"]] == [offer()["name"]]
        assert home.json()["products"][0]["currency"] == "USD"
        listing = c.get("/products?country=us")
        assert listing.json()["products"][0]["newPrice"] == 34.99
        search = c.post("/api/products/search", json={"query":"Lumibricks Newsstand", "country":"us"})
        assert search.status_code == 200
        assert [x["name"] for x in search.json()["products"]] == [offer()["name"]]
        product_id = listing.json()["products"][0]["id"]
        assert c.get(f"/product-detail/{product_id}?country=us").status_code == 200
        assert c.get(f"/product-detail/{product_id}?country=es").status_code == 404
        assert c.get("/home-feed?country=es&variant=USR").json()["products"] == []
        assert c.post("/api/products/search", json={"query":"Lumibricks Newsstand", "country":"es"}).json()["products"] == []
