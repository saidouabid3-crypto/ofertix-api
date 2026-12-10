import asyncio
import os

os.environ.setdefault("FIREBASE_REQUIRED", "false")

from routes import products as product_routes


def _product() -> dict:
    return {
        "id": "impact_1",
        "name": "Wireless charging station",
        "fullTitle": "Wireless charging station",
        "description": "Phone charging accessory",
        "status": "active",
        "visibleToUsers": True,
        "countryCode": "global",
        "country": "global",
        "availableCountries": ["es", "fr", "us"],
        "shipsTo": ["es", "fr", "us"],
        "image": "https://example.com/product.jpg",
        "mainImage": "https://example.com/product.jpg",
        "images": ["https://example.com/product.jpg"],
        "newPrice": 17.32,
        "currency": "EUR",
        "affiliateUrl": "https://example.com/offer",
        "store": "Example",
        "source": "impact",
    }


def test_list_and_search_share_public_product_preparation(monkeypatch):
    monkeypatch.setattr(product_routes, "_stream_products", lambda limit: [_product()])
    monkeypatch.setattr(
        product_routes,
        "load_catalog_config",
        lambda: {
            "publicFilteringEnabled": False,
            "smartRankingEnabled": True,
        },
    )

    listed = asyncio.run(
        product_routes.get_products(country="es", limit=10, page=1)
    )
    searched = asyncio.run(
        product_routes.search_products(
            product_routes.ProductSearchRequest(query="", country="es", limit=10)
        )
    )

    assert listed["count"] == 1
    assert searched["count"] == 1
    assert listed["products"][0]["id"] == searched["products"][0]["id"]
    assert listed["products"][0]["status"] == "active"


def test_spain_requires_consistent_explicit_eur_in_list_search_and_detail(monkeypatch):
    from services.catalog_edge_cache import CatalogEdgeCache

    config = {"publicFilteringEnabled": False, "smartRankingEnabled": True}
    known_eur = {**_product(), "id": "eur"}
    eur_alias = {**_product(), "id": "eur-alias", "store": "Alias Store",
                 "currencyCode": "eur"}
    eur_alias.pop("currency")
    missing = {**_product(), "id": "missing", "store": "Unknown Store"}
    missing.pop("currency")
    usd = {**_product(), "id": "usd", "store": "USD Store", "currency": "USD"}
    conflict = {**_product(), "id": "conflict", "store": "Conflicting Store",
                "currency_code": "USD"}
    rows = {r["id"]: r for r in (known_eur, eur_alias, missing, usd, conflict)}

    class CatalogFixture:
        def collection(self, name):
            assert name == "products"
            return self

        def document(self, product_id):
            class Snapshot:
                id = product_id
                exists = product_id in rows

                def get(self):
                    return self

                def to_dict(self):
                    return rows[product_id]

            return Snapshot()

    monkeypatch.setattr(product_routes, "catalog_cache", CatalogEdgeCache())
    monkeypatch.setattr(product_routes, "_load_catalog_rows", lambda *a, **k: list(rows.values()))
    monkeypatch.setattr(product_routes, "_search_candidates",
                        lambda market, rules: product_routes._prepare_search_candidates(list(rows.values()), market, rules))
    monkeypatch.setattr(product_routes, "load_catalog_config", lambda: config)
    monkeypatch.setattr(product_routes, "db", CatalogFixture())

    async def verify():
        products = await product_routes.get_products(country="es", limit=10, page=1)
        search = await product_routes.search_products(
            product_routes.ProductSearchRequest(query="charging", country="es", limit=10)
        )
        for result in (products, search):
            assert {row["id"]: row["currency"] for row in result["products"]} == {
                "eur": "EUR",
                "eur-alias": "EUR",
            }
        for product_id in ("missing", "usd", "conflict"):
            assert await product_routes._load_public_product(product_id, "es") is None
        assert (await product_routes._load_public_product("eur-alias", "es"))["currency"] == "EUR"
        # This change does not add a EUR requirement to other markets.
        assert (await product_routes._load_public_product("usd", "us"))["currency"] == "USD"

    asyncio.run(verify())
