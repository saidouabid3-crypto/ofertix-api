"""Impact Partner API importer: real catalog fields only, paged, and secret-safe."""

from __future__ import annotations

import logging
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from importers.impact_api import (
    ImpactApiError,
    ImpactClient,
    ImpactSettings,
    MarketDecision,
    _public_error,
    choose_catalogs,
    classify_campaign,
    contract_is_active,
    impact_doc_id,
    main,
    map_coupon,
    map_impact_item,
    order_catalog_work,
    run_impact_import,
)
from services.home_feed_service import _usable
from utils.market_filter import item_available_for_country

SID = "IRdemoSID12345"
TOKEN = "impact-token-DO-NOT-LOG-9f3a"
ROOT = Path(__file__).resolve().parents[2]


class _Store:
    def __init__(self) -> None:
        self.docs: dict[tuple[str, ...], dict] = {}
        self.commits = 0
        self.cursors: list = []

    def collection(self, name: str) -> "_Col":
        return _Col(self, (name,))

    def batch(self) -> "_Batch":
        return _Batch(self)


class _Batch:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.ops: list[tuple] = []

    def set(self, ref: "_Ref", data: dict, merge: bool = False) -> None:
        self.ops.append((ref, dict(data), merge))

    def commit(self) -> None:
        self.store.commits += 1
        for ref, data, merge in self.ops:
            ref.set(data, merge=merge)
        self.ops.clear()


class _Query:
    def __init__(self, store: _Store, path: tuple[str, ...], limit: int | None = None, after: str | None = None):
        self.store = store
        self.path = path
        self.row_limit = limit
        self.after = after

    def order_by(self, _field: str) -> "_Query":
        return self

    def limit(self, size: int) -> "_Query":
        return _Query(self.store, self.path, size, self.after)

    def start_after(self, cursor) -> "_Query":
        # Firestore rejects a DocumentReference here ("has no len()").
        # A snapshot or {"__name__": ref} is valid.
        self.store.cursors.append(cursor)
        if isinstance(cursor, dict):
            named = cursor.get("__name__")
            if not hasattr(named, "id"):
                raise TypeError("start_after name cursor needs a document reference")
            after = named.id
        elif hasattr(cursor, "to_dict") and hasattr(cursor, "id"):
            after = cursor.id
        else:
            raise TypeError("object of type 'DocumentReference' has no len()")
        return _Query(self.store, self.path, self.row_limit, str(after))

    def stream(self) -> list["_Snap"]:
        if self.row_limit is None:
            raise RuntimeError("unbounded read")
        snaps = [
            _Snap(self.store, path, data)
            for path, data in self.store.docs.items()
            if len(path) == len(self.path) + 1 and path[: len(self.path)] == self.path
        ]
        snaps.sort(key=lambda snap: snap.id)
        if self.after is not None:
            snaps = [snap for snap in snaps if snap.id > self.after]
        return snaps[: self.row_limit]


class _Col:
    def __init__(self, store: _Store, path: tuple[str, ...]) -> None:
        self.store = store
        self.path = path

    def order_by(self, field: str) -> _Query:
        return _Query(self.store, self.path).order_by(field)

    def document(self, doc_id: str) -> "_Ref":
        return _Ref(self.store, self.path + (doc_id,))


class _Ref:
    def __init__(self, store: _Store, path: tuple[str, ...]) -> None:
        self.store = store
        self.path = path
        self.id = path[-1]

    def get(self) -> "_Snap":
        data = self.store.docs.get(self.path)
        snap = _Snap(self.store, self.path, data or {})
        snap.exists = data is not None
        return snap

    def set(self, data: dict, merge: bool = False) -> None:
        if merge and self.path in self.store.docs:
            merged = dict(self.store.docs[self.path])
            merged.update(data)
            self.store.docs[self.path] = merged
        else:
            self.store.docs[self.path] = dict(data)


class _Snap:
    def __init__(self, store: _Store, path: tuple[str, ...], data: dict) -> None:
        self.store = store
        self.path = path
        self.id = path[-1]
        self._data = data
        self.exists = True
        self.reference = _Ref(store, path)

    def to_dict(self) -> dict:
        return dict(self._data)


def _settings(**overrides) -> ImpactSettings:
    values = dict(
        account_sid=SID,
        auth_token=TOKEN,
        target_country="es",
        max_items=600,
        page_size=100,
        allowlist=set(),
    )
    values.update(overrides)
    return ImpactSettings(**values)


def _item(number: int, **overrides) -> dict:
    item = {
        "Id": f"product_{number}",
        "CatalogId": "55",
        "CampaignId": "10306",
        "CampaignName": "Nike ES",
        "CatalogItemId": f"SKU-{number}",
        "Name": "Sony wireless headphones",
        "Description": "Over ear headphones",
        "Bullets": [],
        "Manufacturer": "Sony",
        "Url": f"https://shop.example/c/10306?prodsku=SKU-{number}",
        "MobileUrl": f"https://m.shop.example/SKU-{number}",
        "ImageUrl": f"https://cdn.example/sku-{number}.jpg",
        "AdditionalImageUrls": [f"https://cdn.example/sku-{number}-b.jpg"],
        "CurrentPrice": "79.99",
        "OriginalPrice": "99.99",
        "DiscountPercentage": "20",
        "Currency": "EUR",
        "StockAvailability": "InStock",
        "Gtin": "1234567890123",
        "Mpn": "WH1000",
        "Asin": "B00TEST",
        "Category": "Electronics",
        "SubCategory": "Headphones",
        "ExpirationDate": "2030-01-01T00:00:00Z",
        "Promotions": [
            {
                "PromotionId": "spring",
                "PromotionTitle": "Spring sale",
                "PromotionEffectiveDates": "2026-01-01/2026-12-31",
                "GenericRedemptionCode": "SPRING20",
            }
        ],
        "Numeric1": "4.8",
        "Numeric2": "1200",
        "Numeric3": "9",
        "Text1": "excellent",
        "Text2": "loved it",
        "Text3": "top rated",
    }
    item.update(overrides)
    return item


def _spain_market() -> MarketDecision:
    return MarketDecision("es", ["es"], ["es"], explicitly_global=False)


def _paged(key: str, rows: list, page: int, size: int) -> dict:
    start = (page - 1) * size
    chunk = rows[start : start + size]
    pages = max(1, (len(rows) + size - 1) // size) if rows else 1
    return {
        "@page": str(page),
        "@numpages": str(pages),
        "@pagesize": str(size),
        "@total": str(len(rows)),
        key: chunk,
    }


def _relative(request: httpx.Request) -> str:
    marker = "/Mediapartners/"
    path = request.url.path
    account, _, rest = path.split(marker, 1)[1].partition("/")
    assert account == SID
    return "/" + rest


class _Api:
    def __init__(
        self,
        *,
        campaigns: list[dict],
        catalogs: list[dict],
        items: dict[str, list[dict]],
        promotions: list[dict] | None = None,
        deals: dict[str, list[dict]] | None = None,
        ads: list[dict] | None = None,
        fail_campaigns: int = 0,
    ) -> None:
        self.campaigns = campaigns
        self.catalogs = catalogs
        self.items = items
        self.promotions = promotions or []
        self.deals = deals or {}
        self.ads = ads or []
        self.fail_campaigns = fail_campaigns
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.failures = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = _relative(request)
        params = dict(request.url.params)
        self.calls.append((path, params))
        assert request.headers["accept"] == "application/json"
        if self.fail_campaigns and path == "/Campaigns" and self.failures < self.fail_campaigns:
            self.failures += 1
            return httpx.Response(503, json={"message": "unavailable"})
        page = int(params.get("Page", "1"))
        size = int(params.get("PageSize", "100"))
        if path == "/Campaigns":
            assert params.get("InsertionOrderStatus") == "Active"
            return httpx.Response(200, json=_paged("Campaigns", self.campaigns, page, size))
        if path == "/Catalogs":
            rows = [row for row in self.catalogs if str(row["CampaignId"]) == params.get("CampaignId")]
            return httpx.Response(200, json=_paged("Catalogs", rows, page, size))
        if path.startswith("/Campaigns/") and path.count("/") == 2:
            matches = [r for r in self.campaigns if str(r["CampaignId"]) == path.split("/")[-1]]
            if matches:
                return httpx.Response(200, json=matches[0])
        if path.startswith("/Catalogs/") and path.count("/") == 2:
            matches = [r for r in self.catalogs if str(r["Id"]) == path.split("/")[-1]]
            if matches:
                return httpx.Response(200, json=matches[0])
        if path.startswith("/Catalogs/") and path.endswith("/Items"):
            catalog_id = path.split("/")[2]
            return httpx.Response(200, json=_paged("Items", self.items.get(catalog_id, []), page, size))
        if path == "/Promotions":
            return httpx.Response(200, json=_paged("Promotions", self.promotions, page, size))
        if path.endswith("/Deals"):
            assert params.get("State") == "ACTIVE"
            campaign_id = path.split("/")[2]
            return httpx.Response(200, json=_paged("Deals", self.deals.get(campaign_id, []), page, size))
        if path == "/Ads":
            return httpx.Response(200, json=_paged("Ads", self.ads, page, size))
        if path.endswith("/Ads"):
            # Campaign-scoped ads are forbidden on this account.
            return httpx.Response(403, json={"message": "forbidden"})
        return httpx.Response(404, json={"message": "not found"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def item_pages(self) -> list[str]:
        return [params.get("Page", "") for path, params in self.calls if path.endswith("/Items")]


def _run(api: _Api, store: _Store | None = None, **overrides):
    settings = overrides.pop("settings", _settings())
    return run_impact_import(
        db=store,
        settings=settings,
        transport=api.transport(),
        dry_run=overrides.pop("dry_run", False),
        governed=overrides.pop("governed", False),
        sleeper=overrides.pop("sleeper", lambda _delay: None),
        **overrides,
    )


def _products(store: _Store) -> dict[str, dict]:
    return {path[-1]: data for path, data in store.docs.items() if path[0] == "products"}


def _coupons(store: _Store) -> dict[str, dict]:
    return {path[-1]: data for path, data in store.docs.items() if path[0] == "coupons"}


def test_mapping_uses_catalog_fields_and_ignores_placeholder_ratings():
    now = "2026-12-04T00:00:00+00:00"
    mapped = map_impact_item(
        _item(7, CatalogItemId="sku/7"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
        feed_updated_at="2026-12-01T00:00:00+00:00",
    )
    assert mapped is not None
    doc_id, product = mapped

    assert doc_id == "impact_10306_sku_7"
    assert impact_doc_id("10306", "sku/7") == doc_id
    assert product["name"] == "Sony wireless headphones"
    assert product["fullTitle"] == "Sony wireless headphones"
    assert product["description"] == "Over ear headphones"
    assert product["image"] == "https://cdn.example/sku-7.jpg"
    assert product["mainImage"] == product["image"]
    assert product["images"] == [
        "https://cdn.example/sku-7.jpg",
        "https://cdn.example/sku-7-b.jpg",
    ]
    assert product["newPrice"] == 79.99
    assert product["oldPrice"] == 99.99
    assert product["discount"] == 20
    assert product["currency"] == "EUR"
    assert product["store"] == "Nike"
    assert product["campaignId"] == "10306"
    assert product["catalogId"] == "55"
    assert product["catalogItemId"] == "sku/7"
    assert product["brand"] == "Sony"
    assert product["affiliateUrl"] == "https://shop.example/c/10306?prodsku=SKU-7"
    assert product["mobileAffiliateUrl"] == "https://m.shop.example/SKU-7"
    assert product["gtin"] == "1234567890123"
    assert product["mpn"] == "WH1000"
    assert product["asin"] == "B00TEST"
    assert product["categoryName"] == "Electronics"
    assert product["categoryPath"] == "Electronics > Headphones"
    assert product["source"] == "impact_api"
    assert product["affiliateNetwork"] == "impact"
    assert product["priceSource"] == "impact_catalog_api"
    assert product["status"] == "active"
    assert product["visibleToUsers"] is True
    assert product["lastSeenAt"] == now
    assert product["updatedAt"] == now
    assert product["feedUpdatedAt"] == "2026-12-01T00:00:00+00:00"
    assert product["promoCode"] == "SPRING20"
    assert product["promoTitle"] == "Spring sale"
    assert product["promoValidUntil"] == "2026-12-31"
    assert product["countryCode"] == "es"
    assert product["country"] == "es"
    assert product["shipsTo"] == ["es"]
    assert product["availableCountries"] == ["es"]
    assert product["rating"] == 0
    assert product["reviewCount"] == 0
    assert "Numeric1" not in product
    assert "Text1" not in product
    assert "4.8" not in str(product.get("rating"))
    assert "1200" not in str(product.get("reviewCount"))
    assert "placeholder" not in product["image"]

    bullets = map_impact_item(
        _item(8, Description="", Bullets=["Soft earcups", "Folding case"]),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert bullets is not None
    assert "Soft earcups" in bullets[1]["description"]
    assert "Folding case" in bullets[1]["description"]

    same_price = map_impact_item(
        _item(9, OriginalPrice="70.00", DiscountPercentage=""),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert same_price is not None
    assert same_price[1]["oldPrice"] == 0
    assert same_price[1]["discount"] == 0

    computed = map_impact_item(
        _item(10, CurrentPrice="80", OriginalPrice="100", DiscountPercentage=""),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert computed is not None
    assert computed[1]["oldPrice"] == 100
    assert computed[1]["discount"] == 20

    assert map_impact_item(
        _item(11, StockAvailability="OutOfStock"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    ) is None
    assert map_impact_item(
        _item(12, CurrentPrice="0"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    ) is None
    assert map_impact_item(
        _item(13, ImageUrl="", AdditionalImageUrls=[]),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    ) is None
    extra_only = map_impact_item(
        _item(15, ImageUrl="", AdditionalImageUrls=["https://cdn.example/only-extra.jpg"]),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert extra_only is not None
    assert extra_only[1]["image"] == "https://cdn.example/only-extra.jpg"
    assert extra_only[1]["images"] == ["https://cdn.example/only-extra.jpg"]

    expired = map_impact_item(
        _item(14, ExpirationDate="2020-01-01T00:00:00Z"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert expired is not None
    assert expired[1]["isExpired"] is True
    assert expired[1]["status"] == "expired"
    assert expired[1]["visibleToUsers"] is False


def test_currency_disagreement_and_missing_are_rejected_and_revel_remains_monthly():
    now = "2026-12-04T00:00:00+00:00"
    usd_item = _item(
        21,
        Name="Pollinator Bundle",
        CurrentPrice="67.94",
        OriginalPrice="84.93",
        Currency="EUR",
        CurrencyCode="USD",
        Category="home & garden",
        SubCategory="bat houses",
    )
    mapped = map_impact_item(
        usd_item,
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
        catalog_currency="EUR",
    )
    assert mapped is None

    usd_item["Currency"] = "USD"
    consistent = map_impact_item(
        usd_item, market=_spain_market(), catalog_id="55",
        now=now, run_id="run-1", catalog_currency="USD",
    )
    assert consistent[1]["currency"] == "USD"
    assert consistent[1]["newPrice"] == 67.94
    assert consistent[1]["priceCurrencySource"] == "impact_item"
    assert map_impact_item(
        usd_item, market=_spain_market(), catalog_id="55",
        now=now, run_id="run-1", catalog_currency="EUR",
    ) is None

    catalog_only = _item(22, Name="Cedar bat house")
    catalog_only.pop("Currency", None)
    from_catalog = map_impact_item(
        catalog_only,
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
        catalog_currency="USD",
    )
    assert from_catalog is not None
    assert from_catalog[1]["currency"] == "USD"
    assert from_catalog[1]["priceCurrencySource"] == "impact_catalog"

    missing = _item(23)
    missing.pop("Currency", None)
    no_code = map_impact_item(
        missing,
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
        catalog_currency="",
    )
    assert no_code is None

    revel = map_impact_item(
        _item(24, Name="SEAT IBIZA", CampaignName="REVEL", CurrentPrice="304", OriginalPrice="368"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
        catalog_currency="EUR",
    )
    assert revel is not None
    assert revel[1]["priceType"] == "monthly"
    assert revel[1]["pricePeriod"] == "month"
    assert revel[1]["newPrice"] == 304

    phrase = map_impact_item(
        _item(25, Name="Plan hogar", Description="Cuota al mes con instalacion"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert phrase is not None
    assert phrase[1]["priceType"] == "monthly"
    assert phrase[1]["pricePeriod"] == "month"

    once = map_impact_item(
        _item(26, Name="Sony wireless headphones", Description="Over ear headphones"),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert once is not None
    assert once[1]["priceType"] is None
    assert once[1]["pricePeriod"] is None


def test_usd_catalog_is_imported_with_usd_and_spain_filter_uses_market_rules():
    campaigns = [
        {"CampaignId": "1", "CampaignName": "US Shop", "AdvertiserId": "a1", "ShippingRegions": ["US"], "TrackingLink": "https://track.example/us"},
        {"CampaignId": "2", "CampaignName": "Nike ES", "AdvertiserId": "a2", "ShippingRegions": {"ShippingRegion": "SPAIN"}, "TrackingLink": "https://track.example/es"},
        {"CampaignId": "3", "CampaignName": "Zalando EU", "AdvertiserId": "a3", "ShippingRegions": ["EUROPE"], "TrackingLink": "https://track.example/eu"},
        {"CampaignId": "4", "CampaignName": "French Only", "AdvertiserId": "a4", "ShippingRegions": ["FRANCE"], "TrackingLink": "https://track.example/fr"},
    ]
    catalogs = [
        {"Id": "usd", "CampaignId": "2", "Currency": "USD", "DateLastUpdated": "2026-12-01T00:00:00Z"},
        {"Id": "eur", "CampaignId": "2", "Currency": "EUR", "DateLastUpdated": "2026-12-01T00:00:00Z"},
        {"Id": "eu", "CampaignId": "3", "Currency": "eur", "DateLastUpdated": "2026-12-01T00:00:00Z"},
        {"Id": "us", "CampaignId": "1", "Currency": "EUR", "DateLastUpdated": "2026-12-01T00:00:00Z"},
        {"Id": "fr", "CampaignId": "4", "Currency": "EUR", "DateLastUpdated": "2026-12-01T00:00:00Z"},
    ]
    items = {
        "usd": [_item(1, CampaignId="2", CatalogItemId="USD-1", CatalogId="usd", Currency="USD", CurrencyCode="USD")],
        "eur": [_item(2, CampaignId="2", CatalogItemId="ES-1", CatalogId="eur")],
        "eu": [_item(3, CampaignId="3", CampaignName="Zalando EU", CatalogItemId="EU-1", CatalogId="eu", Name="Running shoes")],
        "us": [_item(4, CampaignId="1", CatalogItemId="US-1", CatalogId="us")],
        "fr": [_item(5, CampaignId="4", CatalogItemId="FR-1", CatalogId="fr")],
    }
    api = _Api(campaigns=campaigns, catalogs=catalogs, items=items, promotions=[
        {
            "AdvertiserId": "a2",
            "PromotionIds": "promo-1",
            "PromotionTitle": "Ten off headphones",
            "PromotionEffectiveDates": "2026-01-01/2026-06-30",
            "GenericRedemptionCode": "TENOFF",
        },
        {
            "AdvertiserId": "a2",
            "PromotionIds": "promo-2",
            "PromotionTitle": "Automatic markdown",
            "PromotionEffectiveDates": "2026-01-01/2026-06-30",
            "GenericRedemptionCode": "",
        },
        {
            "AdvertiserId": "a1",
            "PromotionIds": "promo-us",
            "PromotionTitle": "US only code",
            "GenericRedemptionCode": "USA",
        },
    ], deals={
        "2": [
            {
                "Id": "deal-9",
                "CampaignId": "2",
                "Name": "Member delivery",
                "Description": "Free delivery over 30",
                "DefaultPromoCode": "SHIP30",
                "EndDate": "2026-08-01T00:00:00Z",
                "State": "ACTIVE",
            }
        ]
    })
    store = _Store()
    result = _run(api, store)

    assert result["counts"]["imported"] == 3
    assert result["counts"]["catalogs"] == 3
    written = _products(store)
    assert set(written) == {"impact_2_ES-1", "impact_2_USD-1", "impact_3_EU-1"}
    assert written["impact_2_USD-1"]["currency"] == "USD"
    assert written["impact_2_ES-1"]["currency"] == "EUR"
    assert any("/Catalogs/usd/Items" in path for path, _params in api.calls)
    assert not any("/Catalogs/us/" in path for path, _params in api.calls)

    spain = written["impact_2_ES-1"]
    europe = written["impact_3_EU-1"]
    assert spain["countryCode"] == "es"
    assert spain["shipsTo"] == ["es"]
    assert spain["rating"] == 0
    assert spain["reviewCount"] == 0
    assert item_available_for_country(spain, "es") is True
    assert item_available_for_country(spain, "fr") is False
    assert _usable(spain, "es") is True
    assert _usable(spain, "fr") is False

    assert europe["countryCode"] == "global"
    assert europe["isExplicitlyGlobal"] is True
    assert "es" in europe["shipsTo"]
    assert item_available_for_country(europe, "es") is True
    assert item_available_for_country(europe, "us") is False
    assert _usable(europe, "es") is True

    coupons = _coupons(store)
    coded = coupons["impact_promo_promo-1"]
    assert coded["status"] == "active"
    assert coded["source"] == "impact"
    assert coded["code"] == "TENOFF"
    assert coded["expires_at"] == "2026-06-30"
    assert coded["source_url"] == "https://track.example/es"
    assert "code" not in coupons["impact_promo_promo-2"]
    assert "impact_promo_promo-us" not in coupons
    assert coupons["impact_deal_2_deal-9"]["code"] == "SHIP30"
    assert coupons["impact_deal_2_deal-9"]["source_url"] == "https://track.example/es"


def test_allowlist_keeps_a_campaign_the_region_filter_would_drop():
    settings = _settings(allowlist={"77"})
    assert classify_campaign({"CampaignId": "77", "ShippingRegions": ["US"]}, settings) is not None
    assert classify_campaign({"CampaignId": "78", "ShippingRegions": ["US"]}, settings) is None
    spain = classify_campaign({"CampaignId": "2", "ShippingRegions": ["SPAIN"]}, _settings())
    assert spain is not None
    assert spain.country_code == "es"
    europe = classify_campaign({"CampaignId": "3", "ShippingRegions": ["EUROPE"]}, _settings())
    assert europe is not None
    assert europe.explicitly_global is True
    assert "es" in europe.ships_to


def test_paging_stops_at_the_item_cap():
    items = [_item(number, CatalogItemId=f"SKU-{number}") for number in range(1, 11)]
    api = _Api(
        campaigns=[{"CampaignId": "10306", "CampaignName": "Nike ES", "ShippingRegions": ["ES"], "AdvertiserId": "a"}],
        catalogs=[{"Id": "55", "CampaignId": "10306", "Currency": "EUR"}],
        items={"55": items},
    )
    store = _Store()
    result = _run(api, store, settings=_settings(max_items=3, page_size=2))

    assert api.item_pages() == ["1", "2"]
    assert result["capped"] is True
    assert result["counts"]["itemsSeen"] == 3
    assert result["counts"]["imported"] == 3
    assert len(_products(store)) == 3
    assert result["counts"]["expired"] == 0


def test_credentials_are_never_logged(caplog):
    api = _Api(
        campaigns=[{"CampaignId": "10306", "CampaignName": "Nike ES", "ShippingRegions": ["SPAIN"], "AdvertiserId": "a"}],
        catalogs=[{"Id": "55", "CampaignId": "10306", "Currency": "EUR"}],
        items={"55": [_item(1)]},
        fail_campaigns=1,
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers["authorization"]
        return api.handler(request)

    sleeps: list[float] = []
    with caplog.at_level(logging.DEBUG):
        result = run_impact_import(
            db=_Store(),
            settings=_settings(),
            transport=httpx.MockTransport(handler),
            governed=False,
            sleeper=sleeps.append,
        )

    user, _, password = b64decode(seen["authorization"].split(" ", 1)[1]).decode().partition(":")
    assert user == SID
    assert password == TOKEN
    assert sleeps
    assert result["counts"]["imported"] == 1
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert TOKEN not in logged
    assert SID not in logged
    assert TOKEN not in caplog.text
    assert SID not in caplog.text


def test_missing_items_expire_on_the_second_miss_and_are_not_deleted():
    def api_for(items: list[dict]) -> _Api:
        return _Api(
            campaigns=[{"CampaignId": "10306", "CampaignName": "Nike ES", "ShippingRegions": ["SPAIN"], "AdvertiserId": "a"}],
            catalogs=[{"Id": "55", "CampaignId": "10306", "Currency": "EUR"}],
            items={"55": items},
        )

    store = _Store()
    _run(api_for([_item(1, CatalogItemId="KEEP")]), store)
    kept = _products(store)["impact_10306_KEEP"]
    assert kept["status"] == "active"
    assert kept["impactMissStreak"] == 0

    _run(api_for([]), store)
    kept = _products(store)["impact_10306_KEEP"]
    assert kept["impactMissStreak"] == 1
    assert kept["status"] == "active"
    assert kept["visibleToUsers"] is True

    _run(api_for([]), store)
    kept = _products(store)["impact_10306_KEEP"]
    assert kept["impactMissStreak"] == 2
    assert kept["status"] == "expired"
    assert kept["visibleToUsers"] is False
    assert kept["isExpired"] is True
    assert "impact_10306_KEEP" in _products(store)


def test_dry_run_prints_a_sample_without_writing(capsys, monkeypatch):
    api = _Api(
        campaigns=[{"CampaignId": "10306", "CampaignName": "Nike ES", "ShippingRegions": ["SPAIN"], "AdvertiserId": "a"}],
        catalogs=[{"Id": "55", "CampaignId": "10306", "Currency": "EUR"}],
        items={"55": [_item(1)]},
    )
    store = _Store()
    result = _run(api, store, dry_run=True)
    assert result["dryRun"] is True
    assert result["counts"]["imported"] == 1
    assert result["sample"]["name"] == "Sony wireless headphones"
    assert _products(store) == {}

    monkeypatch.setattr(
        "importers.impact_api.run_impact_import",
        lambda **_kwargs: {"counts": result["counts"], "sample": result["sample"]},
    )
    assert main(["--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert "Sony wireless headphones" in printed
    assert TOKEN not in printed
    assert SID not in printed
    assert main([]) == 2


def test_import_records_a_governed_batch_without_hiding_the_product(monkeypatch):
    created = {}

    class _Session:
        def __init__(self, **kwargs) -> None:
            created.update(kwargs)
            self.skipped = 0

        def start(self):
            return self

        def process_product(self, product):
            assert product["rating"] == 0
            return {"importBatchId": "batch-1", "publicVisible": False, "rating": 4.8, "reviewCount": 1200}

        def finalize(self):
            return {"batchId": "batch-1", "status": "completed"}

    monkeypatch.setattr("services.catalog_governance_service.GovernedImportSession", _Session)
    api = _Api(
        campaigns=[{"CampaignId": "10306", "CampaignName": "Nike ES", "ShippingRegions": ["SPAIN"], "AdvertiserId": "a"}],
        catalogs=[{"Id": "55", "CampaignId": "10306", "Currency": "EUR"}],
        items={"55": [_item(1)]},
    )
    store = _Store()
    result = _run(api, store, governed=True)
    product = _products(store)["impact_10306_SKU-1"]
    assert created["source"] == "impact_api"
    assert created["dry_run"] is False
    assert result["governance"]["batchId"] == "batch-1"
    assert product["importBatchId"] == "batch-1"
    assert product["rating"] == 0
    assert product["reviewCount"] == 0
    assert product["visibleToUsers"] is True
    assert product["status"] == "active"


def test_job_routes_require_the_secret_and_impact_configuration(monkeypatch):
    from main import app

    store = _Store()
    with TestClient(app) as client:
        monkeypatch.delenv("JOB_SECRET", raising=False)
        missing_secret = client.post("/api/jobs/import-impact")
        assert missing_secret.status_code == 503

        monkeypatch.setenv("JOB_SECRET", "job-secret")
        hidden = client.get("/api/jobs/import-impact/status")
        assert hidden.status_code == 401

        monkeypatch.delenv("IMPACT_ACCOUNT_SID", raising=False)
        monkeypatch.delenv("IMPACT_AUTH_TOKEN", raising=False)
        missing = client.post(
            "/api/jobs/import-impact",
            headers={"X-Job-Secret": "job-secret"},
        )
        assert missing.status_code == 503
        assert "IMPACT_ACCOUNT_SID" in missing.json()["error"]
        assert "IMPACT_AUTH_TOKEN" in missing.json()["error"]

        monkeypatch.setenv("IMPACT_ACCOUNT_SID", SID)
        monkeypatch.setenv("IMPACT_AUTH_TOKEN", TOKEN)
        monkeypatch.setattr("core.firebase.db", store)
        store.docs[("jobs_status", "impact_import")] = {
            "state": "running",
            "heartbeatAt": datetime.now(timezone.utc).isoformat(),
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "counts": {"imported": 1},
            "error": None,
        }
        busy = client.post(
            "/api/jobs/import-impact",
            headers={"X-Job-Secret": "job-secret"},
        )
        assert busy.status_code == 409

        store.docs[("jobs_status", "impact_import")]["state"] = "done"
        store.docs[("jobs_status", "impact_import")]["error"] = "ImpactApiError"
        status = client.get(
            "/api/jobs/import-impact/status",
            headers={"X-Job-Secret": "job-secret"},
        )
        assert status.status_code == 200
        body = status.json()["data"]
        assert body["state"] == "done"
        assert body["counts"]["imported"] == 1
        assert body["error"] == "ImpactApiError"
        assert body["heartbeatAt"]

        started = {"called": False}

        def fake_begin(client=None):
            started["called"] = True
            return {"state": "running", "counts": {"imported": 0}, "heartbeatAt": "now", "error": None}

        monkeypatch.setattr("importers.impact_api.begin_impact_import", fake_begin)
        store.docs[("jobs_status", "impact_import")]["heartbeatAt"] = (
            datetime.now(timezone.utc) - timedelta(hours=2)
        ).isoformat()
        accepted = client.post(
            "/api/jobs/import-impact",
            headers={"X-Job-Secret": "job-secret"},
        )
        assert accepted.status_code == 200
        assert accepted.json()["data"]["state"] == "running"
        assert started["called"] is True


def test_schedule_and_blueprint_name_the_impact_settings_without_secrets():
    workflow = (ROOT / ".github/workflows/impact-import.yml").read_text(encoding="utf-8")
    assert 'cron: "15 5,17 * * *"' in workflow
    assert "https://ofertix-api.onrender.com/health/ready" in workflow
    assert "--retry 6" in workflow
    assert "--retry-delay 20" in workflow
    assert "X-Job-Secret: ${{ secrets.ALVENOOK_JOB_SECRET }}" in workflow
    assert TOKEN not in workflow
    assert "type: cron" not in (ROOT / "render.yaml").read_text(encoding="utf-8")

    blueprint = (ROOT / "render.yaml").read_text(encoding="utf-8")
    example = (ROOT / "backend" / ".env.example").read_text(encoding="utf-8")
    for key in (
        "IMPACT_ACCOUNT_SID",
        "IMPACT_AUTH_TOKEN",
        "IMPACT_TARGET_COUNTRY",
        "IMPACT_MAX_ITEMS_PER_RUN",
        "IMPACT_PAGE_SIZE",
        "IMPACT_CAMPAIGN_ALLOWLIST",
    ):
        assert f"- key: {key}\n        sync: false" in blueprint
        assert f"{key}=" in example
    assert "IMPACT_ACCOUNT_SID=\n" in example
    assert "IMPACT_AUTH_TOKEN=\n" in example


def test_spain_service_area_beats_an_italy_feed_with_the_same_item_id():
    campaign_id = "900"
    shared_id = "REV-1"
    api = _Api(
        campaigns=[
            {
                "CampaignId": campaign_id,
                "CampaignName": "REVEL ES",
                "AdvertiserId": "revel",
                "ShippingRegions": ["SPAIN"],
                "TrackingLink": "https://track.example/revel",
                "ContractStatus": "Active",
            }
        ],
        catalogs=[
            {"Id": "it-feed", "CampaignId": campaign_id, "Currency": "EUR", "ServiceAreas": "ITALY"},
            {"Id": "es-feed", "CampaignId": campaign_id, "Currency": "EUR", "ServiceAreas": ["SPAIN"]},
            {"Id": "usd-feed", "CampaignId": campaign_id, "Currency": "USD", "ServiceAreas": "SPAIN"},
        ],
        items={
            "it-feed": [
                _item(
                    1,
                    CampaignId=campaign_id,
                    CatalogId="it-feed",
                    CatalogItemId=shared_id,
                    CurrentPrice="99.00",
                    Name="Italy headphones",
                )
            ],
            "es-feed": [
                _item(
                    2,
                    CampaignId=campaign_id,
                    CatalogId="es-feed",
                    CatalogItemId=shared_id,
                    CurrentPrice="19.00",
                    Name="Spain headphones",
                ),
                _item(
                    3,
                    CampaignId=campaign_id,
                    CatalogId="es-feed",
                    CatalogItemId=shared_id,
                    CurrentPrice="80.00",
                    Name="Spain headphones later",
                ),
            ],
            "usd-feed": [
                _item(
                    4,
                    CampaignId=campaign_id,
                    CatalogId="usd-feed",
                    CatalogItemId="USD-1",
                    Currency="USD",
                    CurrencyCode="USD",
                )
            ],
        },
    )
    store = _Store()
    result = _run(api, store)
    products = _products(store)
    doc_id = f"impact_{campaign_id}_{shared_id}"

    assert products[doc_id]["newPrice"] == 19.0
    assert products[doc_id]["catalogId"] == "es-feed"
    assert products[doc_id]["currency"] == "EUR"
    usd = products["impact_900_USD-1"]
    assert usd["currency"] == "USD"
    assert usd["newPrice"] == 79.99
    assert result["counts"]["imported"] == 2
    assert result["counts"]["catalogs"] == 2
    requested = [path for path, _params in api.calls]
    assert "/Catalogs/es-feed/Items" in requested
    assert "/Catalogs/it-feed/Items" not in requested
    assert "/Catalogs/usd-feed/Items" in requested


def test_empty_service_areas_follow_the_campaign():
    market = _spain_market()
    settings = _settings()
    chosen = [
        catalog["Id"]
        for catalog in choose_catalogs(
            [
                {"Id": "it", "Currency": "EUR", "ServiceAreas": "ITALY"},
                {"Id": "es", "Currency": "EUR", "ServiceAreas": ["SPAIN"]},
                {"Id": "empty", "Currency": "EUR", "ServiceAreas": []},
                {"Id": "blank", "Currency": "EUR", "ServiceAreas": ""},
                {"Id": "usd", "Currency": "USD", "ServiceAreas": "SPAIN"},
                {"Id": "eu", "Currency": "EUR", "ServiceAreas": "EUROPE"},
            ],
            market,
            settings,
        )
    ]
    assert chosen == ["es", "usd", "eu", "empty", "blank"]

    italy_only = choose_catalogs(
        [
            {"Id": "it", "Currency": "EUR", "ServiceAreas": "ITALY"},
            {"Id": "missing", "Currency": "EUR"},
        ],
        market,
        settings,
    )
    assert [catalog["Id"] for catalog in italy_only] == ["missing"]

    us_market = MarketDecision("us", ["us"], ["us"], explicitly_global=False, allowlisted=True)
    assert choose_catalogs([{"Id": "missing", "Currency": "EUR"}], us_market, settings) == []

    api = _Api(
        campaigns=[
            {
                "CampaignId": "1",
                "CampaignName": "Open ES",
                "AdvertiserId": "a",
                "ShippingRegions": ["SPAIN"],
                "TrackingLink": "https://track.example/open",
            },
            {
                "CampaignId": "2",
                "CampaignName": "EU Shop",
                "AdvertiserId": "b",
                "ShippingRegions": ["EUROPE"],
                "TrackingLink": "https://track.example/eu",
            },
        ],
        catalogs=[
            {"Id": "open", "CampaignId": "1", "Currency": "EUR"},
            {"Id": "italy", "CampaignId": "2", "Currency": "EUR", "ServiceAreas": "ITALY"},
        ],
        items={
            "open": [_item(1, CampaignId="1", CatalogId="open", CatalogItemId="OPEN-1")],
            "italy": [_item(2, CampaignId="2", CatalogId="italy", CatalogItemId="IT-1", CurrentPrice="50")],
        },
    )
    store = _Store()
    result = _run(api, store)
    assert set(_products(store)) == {"impact_1_OPEN-1"}
    assert result["counts"]["imported"] == 1
    assert "/Catalogs/italy/Items" not in [path for path, _params in api.calls]


def test_suspended_contract_is_not_imported_when_the_field_is_present():
    assert contract_is_active({"CampaignId": "1", "ShippingRegions": ["SPAIN"]}) is True
    assert contract_is_active({"ContractStatus": "", "ShippingRegions": ["SPAIN"]}) is True
    assert contract_is_active({"ContractStatus": "Active"}) is True
    assert contract_is_active({"ContractStatus": "Suspended"}) is False

    api = _Api(
        campaigns=[
            {
                "CampaignId": "1",
                "CampaignName": "Paused ES",
                "AdvertiserId": "a",
                "ShippingRegions": ["SPAIN"],
                "ContractStatus": "Suspended",
                "TrackingLink": "https://track.example/paused",
            },
            {
                "CampaignId": "2",
                "CampaignName": "Live ES",
                "AdvertiserId": "b",
                "ShippingRegions": ["SPAIN"],
                "ContractStatus": "Active",
                "TrackingLink": "https://track.example/live",
            },
            {
                "CampaignId": "3",
                "CampaignName": "Legacy ES",
                "AdvertiserId": "c",
                "ShippingRegions": ["ES"],
                "TrackingLink": "https://track.example/legacy",
            },
        ],
        catalogs=[
            {"Id": "paused", "CampaignId": "1", "Currency": "EUR", "ServiceAreas": "SPAIN"},
            {"Id": "live", "CampaignId": "2", "Currency": "EUR", "ServiceAreas": "SPAIN"},
            {"Id": "legacy", "CampaignId": "3", "Currency": "EUR"},
        ],
        items={
            "paused": [_item(1, CampaignId="1", CatalogId="paused", CatalogItemId="PAUSE-1")],
            "live": [_item(2, CampaignId="2", CatalogId="live", CatalogItemId="LIVE-1")],
            "legacy": [_item(3, CampaignId="3", CatalogId="legacy", CatalogItemId="OLD-1")],
        },
    )
    store = _Store()
    result = _run(api, store)
    assert result["counts"]["campaigns"] == 2
    assert result["counts"]["imported"] == 2
    assert set(_products(store)) == {"impact_2_LIVE-1", "impact_3_OLD-1"}
    requested = [path for path, _params in api.calls]
    assert not any("CampaignId=1" in path or path.startswith("/Catalogs/paused") for path in requested)
    assert all(params.get("CampaignId") != "1" for path, params in api.calls if path == "/Catalogs")


def test_coupon_code_stays_off_the_document_when_the_partner_sent_none():
    campaign = {"CampaignId": "2", "CampaignName": "Nike ES", "TrackingLink": "https://track.example/es"}
    mapped = map_coupon(
        {
            "PromotionIds": "promo-empty",
            "PromotionTitle": "No code",
            "GenericRedemptionCode": "   ",
            "PromotionEffectiveDates": "2026-01-01/2026-02-01",
        },
        campaign=campaign,
        kind="promo",
        now="2026-12-04T00:00:00+00:00",
    )
    assert mapped is not None
    assert "code" not in mapped[1]
    assert mapped[1]["source_url"] == "https://track.example/es"
    assert mapped[1]["status"] == "active"
    assert mapped[1]["source"] == "impact"


def test_coupon_ads_fill_blank_deal_codes_and_skip_the_rest():
    now_settings = _settings(page_size=1)
    api = _Api(
        campaigns=[
            {
                "CampaignId": "12108",
                "CampaignName": "DHgate",
                "AdvertiserId": "dh",
                "ShippingRegions": ["SPAIN"],
                "TrackingLink": "https://track.example/dh",
            },
            {
                "CampaignId": "77",
                "CampaignName": "FLEXTAIL",
                "AdvertiserId": "fx",
                "ShippingRegions": ["SPAIN"],
                "TrackingLink": "https://track.example/fx",
            },
        ],
        catalogs=[
            {"Id": "dh", "CampaignId": "12108", "Currency": "USD"},
            {"Id": "fx", "CampaignId": "77", "Currency": "EUR"},
        ],
        items={
            "dh": [_item(1, CampaignId="12108", CatalogId="dh", CatalogItemId="DH-1", Currency="USD", CurrencyCode="USD")],
            "fx": [_item(2, CampaignId="77", CatalogId="fx", CatalogItemId="FX-1")],
        },
        deals={
            "12108": [
                {
                    "Id": "deal-dh",
                    "CampaignId": "12108",
                    "Name": "DHgate spring",
                    "Description": "Seasonal code",
                    "DefaultPromoCode": "",
                    "EndDate": "2026-12-31T00:00:00Z",
                    "State": "ACTIVE",
                }
            ]
        },
        ads=[
            {
                "Id": "ad-dh",
                "Name": "DHgate coupon",
                "Description": "Use the code at checkout",
                "CampaignId": "12108",
                "Type": "COUPON",
                "TrackingLink": "https://track.example/dh-ad",
                "DealId": "deal-dh",
                "DealName": "DHgate spring",
                "DealState": "ACTIVE",
                "DealDefaultPromoCode": "DHBF100",
                "DealEndDate": "2026-12-31T00:00:00Z",
            },
            {
                "Id": "ad-dh-dup",
                "Name": "Same DHgate code again",
                "CampaignId": "12108",
                "Type": "TEXT_LINK",
                "TrackingLink": "https://track.example/dh-dup",
                "DealDefaultPromoCode": "DHBF100",
            },
            {
                "Id": "ad-fx",
                "Name": "FLEXTAIL shipping",
                "CampaignId": "77",
                "Type": "TEXT_LINK",
                "TrackingLink": "https://track.example/fx-ad",
                "DealDefaultPromoCode": "NEW10",
                "DiscountType": "FIXED",
                "DiscountAmount": "10",
                "DiscountCurrency": "USD",
                "DealState": "ACTIVE",
                "DealEndDate": "2026-12-31T00:00:00Z",
            },
            {
                "Id": "ad-blank",
                "Name": "Banner with no code",
                "CampaignId": "77",
                "Type": "BANNER",
                "TrackingLink": "https://track.example/banner",
            },
            {
                "Id": "ad-nocode-coupon",
                "Name": "Coupon creative without a number",
                "CampaignId": "77",
                "Type": "COUPON",
                "TrackingLink": "https://track.example/plain",
                "DealState": "ACTIVE",
            },
            {
                "Id": "ad-old",
                "Name": "Expired FLEXTAIL",
                "CampaignId": "77",
                "Type": "COUPON",
                "TrackingLink": "https://track.example/old",
                "DealDefaultPromoCode": "OLD10",
                "DealState": "EXPIRED",
                "EndDate": "2020-01-01T00:00:00Z",
            },
            {
                "Id": "ad-other",
                "Name": "Not our campaign",
                "CampaignId": "999",
                "Type": "COUPON",
                "DealDefaultPromoCode": "NOPE",
                "TrackingLink": "https://track.example/nope",
            },
        ],
    )
    store = _Store()
    result = _run(api, store, settings=now_settings)
    coupons = _coupons(store)

    deal = coupons["impact_deal_12108_deal-dh"]
    assert deal["code"] == "DHBF100"
    assert deal["source_url"] == "https://track.example/dh-ad"
    assert deal["discount_label"] == ""
    assert "impact_ad_12108_ad-dh" not in coupons
    assert "impact_ad_12108_ad-dh-dup" not in coupons

    flextail = coupons["impact_ad_77_ad-fx"]
    assert flextail["code"] == "NEW10"
    assert flextail["discount_label"] == "10 USD"
    assert flextail["currency"] == "USD"
    assert flextail["source_url"] == "https://track.example/fx-ad"

    plain = coupons["impact_ad_77_ad-nocode-coupon"]
    assert "code" not in plain
    assert plain["discount_label"] == ""
    assert plain["source_url"] == "https://track.example/plain"

    assert "impact_ad_77_ad-blank" not in coupons
    assert "impact_ad_77_ad-old" not in coupons
    assert "impact_ad_999_ad-other" not in coupons
    assert result["counts"]["coupons"] >= 3
    assert not any(path.endswith("/Ads") and path != "/Ads" for path, _params in api.calls)
    assert [params["Page"] for path, params in api.calls if path == "/Ads"] == ["1", "2", "3", "4", "5", "6", "7"]

    usd = _products(store)["impact_12108_DH-1"]
    assert usd["currency"] == "USD"
    assert usd["newPrice"] == 79.99


def test_small_eur_catalogs_are_read_before_usd_and_in_full():
    revel = [
        _item(i, CampaignId="30003", CatalogId="revel", CatalogItemId=f"RV-{i}", Currency="EUR", CurrencyCode="EUR")
        for i in range(3)
    ]
    box = [
        _item(i, CampaignId="11720", CatalogId="box", CatalogItemId=f"BB-{i}", Name=f"Bat house {i}")
        for i in range(2)
    ]
    large = [
        _item(i, CampaignId="2", CatalogId="es-large", CatalogItemId=f"ES-{i}")
        for i in range(15)
    ]
    dh = [
        _item(
            i,
            CampaignId="12108",
            CatalogId="dh",
            CatalogItemId=f"DH-{i}",
            Currency="USD",
            CurrencyCode="USD",
            CurrentPrice="12.00",
        )
        for i in range(20)
    ]
    api = _Api(
        campaigns=[
            {"CampaignId": "12108", "CampaignName": "DHgate", "ShippingRegions": ["WORLDWIDE"], "AdvertiserId": "dh"},
            {"CampaignId": "2", "CampaignName": "Spain Shop", "ShippingRegions": ["SPAIN"], "AdvertiserId": "es"},
            {"CampaignId": "30003", "CampaignName": "REVEL", "ShippingRegions": ["SPAIN"], "AdvertiserId": "rv"},
            {"CampaignId": "11720", "CampaignName": "Big Bat Box", "ShippingRegions": ["SPAIN"], "AdvertiserId": "bb"},
        ],
        catalogs=[
            {"Id": "dh", "CampaignId": "12108", "Currency": "USD", "NumberOfItems": "1340000"},
            {"Id": "es-large", "CampaignId": "2", "Currency": "EUR", "ServiceAreas": ["SPAIN"]},
            {"Id": "revel", "CampaignId": "30003", "Currency": "EUR", "ServiceAreas": ["SPAIN"], "NumberOfItems": "49"},
            {"Id": "box", "CampaignId": "11720", "Currency": "EUR", "ServiceAreas": "SPAIN", "NumberOfItems": 42},
        ],
        items={"dh": dh, "es-large": large, "revel": revel, "box": box},
    )
    store = _Store()
    result = _run(api, store, settings=_settings(max_items=10, max_items_per_catalog=4, page_size=10))
    products = _products(store)
    assert sum(1 for key in products if key.startswith("impact_30003_")) == 3
    assert sum(1 for key in products if key.startswith("impact_11720_")) == 2
    assert sum(1 for key in products if key.startswith("impact_2_")) == 4
    assert sum(1 for key in products if key.startswith("impact_12108_")) == 1
    assert products["impact_12108_DH-0"]["currency"] == "USD"
    assert products["impact_12108_DH-0"]["newPrice"] == 12.0
    assert products["impact_30003_RV-0"]["currency"] == "EUR"
    item_paths = [path for path, _params in api.calls if path.endswith("/Items")]
    assert item_paths[:2] == ["/Catalogs/box/Items", "/Catalogs/revel/Items"]
    assert item_paths.index("/Catalogs/dh/Items") > item_paths.index("/Catalogs/revel/Items")
    assert result["counts"]["catalogsCapped"] >= 1


def test_small_eu_catalog_is_finished_after_the_run_cap():
    shared = "SHARED-1"
    api = _Api(
        campaigns=[
            {
                "CampaignId": "30003",
                "CampaignName": "REVEL",
                "ShippingRegions": ["SPAIN"],
                "AdvertiserId": "rv",
                "TrackingLink": "https://track.example/revel",
            }
        ],
        catalogs=[
            {"Id": "es-big", "CampaignId": "30003", "Currency": "EUR", "ServiceAreas": ["SPAIN"]},
            {
                "Id": "eu-small",
                "CampaignId": "30003",
                "Currency": "EUR",
                "ServiceAreas": "EUROPE",
                "NumberOfItems": 3,
            },
        ],
        items={
            "es-big": [
                _item(1, CampaignId="30003", CatalogId="es-big", CatalogItemId=shared, CurrentPrice="19.00", Name="Spain car"),
                _item(2, CampaignId="30003", CatalogId="es-big", CatalogItemId="ES-ONLY", CurrentPrice="30.00"),
            ],
            "eu-small": [
                _item(3, CampaignId="30003", CatalogId="eu-small", CatalogItemId=shared, CurrentPrice="99.00", Name="EU car"),
                _item(4, CampaignId="30003", CatalogId="eu-small", CatalogItemId="EU-2", CurrentPrice="40.00"),
                _item(5, CampaignId="30003", CatalogId="eu-small", CatalogItemId="EU-3", CurrentPrice="41.00"),
            ],
        },
    )
    store = _Store()
    result = _run(api, store, settings=_settings(max_items=2, max_items_per_catalog=200, page_size=10))
    products = _products(store)
    assert products[f"impact_30003_{shared}"]["newPrice"] == 19.0
    assert products[f"impact_30003_{shared}"]["catalogId"] == "es-big"
    assert products[f"impact_30003_{shared}"]["currency"] == "EUR"
    assert "impact_30003_EU-2" in products
    assert "impact_30003_EU-3" in products
    assert result["capped"] is True


def test_oppo_es_integer_prices_are_cents_and_other_catalogs_stay_major_units():
    """Live Impact rows, not a blanket /100.

    Campaign 38996 catalog 26650 stores CurrentPrice/OriginalPrice as integer
    cents (27900/37900 for Reno13 F, whose struck shelf price is 379.00 EUR;
    179900 for Find X10 Pro Max, published at 1,799 EUR; 1490/1990 for the
    45W charger). Partner docs type those fields as major-unit strings
    ("719.10"). REVEL 304 and DHgate 44193.97 are already major units.
    A decimal on the OPPO catalog is left alone. Currency is not converted.
    """
    now = "2026-12-07T17:39:33+00:00"
    reno = map_impact_item(
        {
            "Id": "product_26650_5011100436",
            "CatalogId": "26650",
            "CampaignId": "38996",
            "CampaignName": "OPPO ES",
            "CatalogItemId": "5011100436",
            "Name": "OPPO Reno13 F 5G 8 GB RAM + 256 GB ROM Graphite Grey",
            "Description": "Smartphone con bater&#237;a de 5800 mAh &amp; carga SUPERVOOC de 45W",
            "Manufacturer": "OPPO",
            "Url": "https://oppoes.pxf.io/c/7309125/3254208/38996?prodsku=5011100436",
            "ImageUrl": "https://opsg-imgcdn-eu.heytapimg.com/media/202610/23/5257118e1ad45e4d073f85a33bc7adb9.png",
            "CurrentPrice": "27900",
            "OriginalPrice": "37900",
            "DiscountPercentage": "",
            "Currency": "EUR",
            "StockAvailability": "InStock",
            "Category": "Electronics > Communications > Telephony > Mobile Phones",
            "Mpn": "5011100436",
        },
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-oppo",
        catalog_currency="EUR",
    )
    assert reno is not None
    assert reno[0] == "impact_38996_5011100436"
    assert reno[1]["newPrice"] == 279.0
    assert reno[1]["oldPrice"] == 379.0
    assert reno[1]["discount"] == 26
    assert reno[1]["currency"] == "EUR"
    assert reno[1]["currencyCode"] == "EUR"
    assert "batería" in reno[1]["description"]
    assert "&" in reno[1]["description"]
    assert "&#039;" not in reno[1]["description"]
    assert "&amp;" not in reno[1]["description"]

    flagship = map_impact_item(
        _item(
            30,
            CampaignId="38996",
            CampaignName="OPPO ES",
            CatalogId="26650",
            CatalogItemId="5011100958",
            Name="OPPO Find X10 Pro Max 12GB + 512GB Luna White",
            CurrentPrice=179900,
            OriginalPrice="",
            DiscountPercentage="",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-oppo",
        catalog_currency="EUR",
    )
    assert flagship is not None
    assert flagship[1]["newPrice"] == 1799.0
    assert flagship[1]["oldPrice"] == 0
    assert flagship[1]["currency"] == "EUR"

    charger = map_impact_item(
        _item(
            31,
            CampaignId="38996",
            CatalogId="26650",
            CatalogItemId="5051100478",
            Name="OPPO SUPERVOOC 45W Charger",
            CurrentPrice="1490",
            OriginalPrice="1990",
            DiscountPercentage="",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-oppo",
        catalog_currency="EUR",
    )
    assert charger is not None
    assert charger[1]["newPrice"] == 14.9
    assert charger[1]["oldPrice"] == 19.9
    assert charger[1]["currency"] == "EUR"

    already_major = map_impact_item(
        _item(
            32,
            CampaignId="38996",
            CatalogId="26650",
            CurrentPrice="14.90",
            OriginalPrice="19.90",
            DiscountPercentage="",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-oppo",
        catalog_currency="EUR",
    )
    assert already_major is not None
    assert already_major[1]["newPrice"] == 14.9
    assert already_major[1]["oldPrice"] == 19.9

    revel = map_impact_item(
        _item(
            33,
            CampaignId="46934",
            CampaignName="REVEL",
            CatalogId="revel-es",
            Name="SEAT IBIZA",
            CurrentPrice="304",
            OriginalPrice="368",
            DiscountPercentage="",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="revel-es",
        now=now,
        run_id="run-revel",
        catalog_currency="EUR",
    )
    assert revel is not None
    assert revel[1]["newPrice"] == 304
    assert revel[1]["oldPrice"] == 368
    assert revel[1]["currency"] == "EUR"

    tractor = map_impact_item(
        _item(
            34,
            CampaignId="12108",
            CampaignName="DHgate",
            CatalogId="dhgate",
            Name="High end 1404 agricultural tractor",
            CurrentPrice="44193.97",
            OriginalPrice="",
            DiscountPercentage="",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="dhgate",
        now=now,
        run_id="run-dh",
        catalog_currency="EUR",
    )
    assert tractor is not None
    assert tractor[1]["newPrice"] == 44193.97
    assert tractor[1]["currency"] == "EUR"


def test_catalog_titles_decode_html_entities_without_scaling_the_price():
    now = "2026-12-07T00:00:00+00:00"
    # Title and price taken from the live DHgate campaign 12108 row.
    earrings = map_impact_item(
        {
            "Id": "product_dh_earrings",
            "CatalogId": "dhgate",
            "CampaignId": "12108",
            "CampaignName": "DHgate",
            "CatalogItemId": "earrings-1",
            "Name": "925 Sterling Silver Long Blue Crystal Love Earrings For Women&#039;S",
            "Description": "Fits a 1/4&quot; bracelet &amp; gift box",
            "Bullets": ["Men&#039;s and women&#039;s"],
            "Url": "https://dhgate.example/c/12108?prodsku=earrings-1",
            "ImageUrl": "https://cdn.example/earrings.jpg",
            "CurrentPrice": "5.16",
            "OriginalPrice": "5.16",
            "DiscountPercentage": "",
            "Currency": "EUR",
            "StockAvailability": "InStock",
            "Category": "Jewelry",
        },
        market=_spain_market(),
        catalog_id="dhgate",
        now=now,
        run_id="run-dh",
        catalog_currency="EUR",
    )
    assert earrings is not None
    assert earrings[1]["fullTitle"] == "925 Sterling Silver Long Blue Crystal Love Earrings For Women\u0027S"
    assert "&#039;" not in earrings[1]["name"]
    assert earrings[1]["description"] == 'Fits a 1/4" bracelet & gift box'
    assert earrings[1]["newPrice"] == 5.16
    assert earrings[1]["currency"] == "EUR"

    bullets = map_impact_item(
        _item(35, Description="", Bullets=["Men&#039;s case &amp; strap"]),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-1",
    )
    assert bullets is not None
    assert bullets[1]["description"] == "Men's case & strap"

    coupon = map_coupon(
        {
            "PromotionTitle": "10% off Women&#039;s",
            "PromotionIds": "promo-women",
            "GenericRedemptionCode": "SAVE",
        },
        campaign={"CampaignId": "12108", "CampaignName": "DHgate"},
        kind="promo",
        now=now,
    )
    assert coupon is not None
    assert coupon[1]["title"] == "10% off Women's"
    assert coupon[1]["description"] == "10% off Women's"


def test_next_import_upserts_corrected_oppo_price_without_deleting_the_row():
    doc_id = "impact_38996_5011100436"
    api = _Api(
        campaigns=[{
            "CampaignId": "38996",
            "CampaignName": "OPPO ES",
            "AdvertiserId": "oppo",
            "ShippingRegions": ["SPAIN"],
            "TrackingLink": "https://oppoes.pxf.io/c/7309125/3254208/38996",
        }],
        catalogs=[{
            "Id": "26650",
            "CampaignId": "38996",
            "Currency": "EUR",
            "Name": "OPPO ES",
            "NumberOfItems": "1",
        }],
        items={"26650": [{
            "Id": "product_26650_5011100436",
            "CatalogId": "26650",
            "CampaignId": "38996",
            "CampaignName": "OPPO ES",
            "CatalogItemId": "5011100436",
            "Name": "OPPO Reno13 F 5G 8 GB RAM + 256 GB ROM Graphite Grey",
            "Description": "Carga SUPERVOOC &amp; bater&#237;a de 5800 mAh",
            "Url": "https://oppoes.pxf.io/c/7309125/3254208/38996?prodsku=5011100436",
            "ImageUrl": "https://opsg-imgcdn-eu.heytapimg.com/media/202610/23/5257118e1ad45e4d073f85a33bc7adb9.png",
            "CurrentPrice": "27900",
            "OriginalPrice": "37900",
            "DiscountPercentage": "",
            "Currency": "EUR",
            "StockAvailability": "InStock",
            "Category": "Electronics",
        }]},
    )
    store = _Store()
    store.docs[("products", doc_id)] = {
        "id": doc_id,
        "name": "OPPO Reno13 F 5G 8 GB RAM + 256 GB ROM Graphite Grey",
        "newPrice": 27900.0,
        "oldPrice": 37900.0,
        "currency": "EUR",
        "source": "impact_api",
        "keeper": "do-not-delete",
    }
    result = _run(api, store)
    products = _products(store)
    assert set(products) == {doc_id}
    product = products[doc_id]
    assert product["newPrice"] == 279.0
    assert product["oldPrice"] == 379.0
    assert product["currency"] == "EUR"
    assert product["description"] == "Carga SUPERVOOC & batería de 5800 mAh"
    assert product["keeper"] == "do-not-delete"
    assert result["counts"]["imported"] == 1
    assert result["counts"]["expired"] == 0


def test_csv_impact_feed_uses_the_same_price_and_entity_rules():
    from importers.impact import build_impact_product

    reno = build_impact_product({
        "Sku": "5011100436",
        "Program Id": "38996",
        "Catalog Id": "26650",
        "Program Names": "OPPO ES",
        "Name": "OPPO Reno13 F 5G Women&#039;s edition",
        "Description": "5800 mAh &amp; 45W",
        "Image Url": "https://cdn.example/reno.jpg",
        "Url": "https://oppoes.pxf.io/c/7309125/3254208/38996?prodsku=5011100436",
        "Current Price": "27900",
        "Original Price": "37900",
        "Currency": "EUR",
    })
    assert reno is not None
    assert reno["newPrice"] == 279.0
    assert reno["oldPrice"] == 379.0
    assert reno["currency"] == "EUR"
    assert reno["fullTitle"] == "OPPO Reno13 F 5G Women's edition"
    assert reno["description"] == "5800 mAh & 45W"

    ibiza = build_impact_product({
        "Sku": "ibiza",
        "Program Id": "46934",
        "Catalog Id": "revel-es",
        "Program Names": "REVEL",
        "Name": "SEAT IBIZA",
        "Image Url": "https://cdn.example/ibiza.jpg",
        "Url": "https://revel.example/ibiza",
        "Current Price": "304",
        "Original Price": "368",
        "Currency": "EUR",
    })
    assert ibiza is not None
    assert ibiza["newPrice"] == 304
    assert ibiza["oldPrice"] == 368
    assert ibiza["currency"] == "EUR"


def test_home_feed_preparation_keeps_a_corrected_impact_price():
    """A shelf price that is already in euros stays in euros on the way out."""
    from services.public_product_service import prepare_public_product

    item = prepare_public_product(
        {
            "id": "impact_38996_5011100436",
            "name": "OPPO Reno13 F 5G",
            "fullTitle": "OPPO Reno13 F 5G",
            "description": "Carga SUPERVOOC & batería",
            "newPrice": 279.0,
            "oldPrice": 379.0,
            "currency": "EUR",
            "image": "https://cdn.example/reno.jpg",
            "source": "impact_api",
            "countryCode": "es",
            "country": "es",
            "shipsTo": ["es"],
            "availableCountries": ["es"],
            "status": "active",
            "visibleToUsers": True,
            "category": "phones",
            "categoryGroup": "phones",
            "categoryConfidence": 0.9,
        },
        "es",
    )
    assert item["newPrice"] == 279.0
    assert item["oldPrice"] == 379.0
    assert item["currency"] == "EUR"
    assert item["name"] == "OPPO Reno13 F 5G"
    assert "&#" not in item["description"]


def _served(overrides: dict) -> dict:
    from services.public_product_service import prepare_public_product

    raw = {
        "id": "impact_38996_5011100430",
        "name": "OPPO Reno13 Pro 5G",
        "fullTitle": "OPPO Reno13 Pro 5G",
        "description": "the buyer don&#039;t need to pay",
        "image": "https://cdn.example/reno.jpg",
        "newPrice": 59900.0,
        "oldPrice": 79900.0,
        "discount": 80,
        "currency": "EUR",
        "currencyCode": "EUR",
        "store": "OPPO",
        "source": "impact_api",
        "campaignId": "38996",
        "catalogId": "26650",
        "status": "active",
        "visibleToUsers": True,
        "countryCode": "es",
        "country": "es",
        "shipsTo": ["es"],
        "availableCountries": ["es"],
        "category": "phones",
        "categoryGroup": "phones",
        "categoryConfidence": 0.9,
        "rating": 0,
        "reviewCount": 0,
    }
    raw.update(overrides)
    return prepare_public_product(raw, "es")


def test_decimal_cent_strings_are_divided_only_for_the_oppo_catalog():
    """The live 8 Dec import stored 59900.00 because the amount was not a bare integer.

    Impact types CurrentPrice as a decimal string. OPPO sends cents as
    "59900.00" / "1490.00". "14.90" on that catalog is already euros.
    """
    now = "2026-12-08T05:30:48+00:00"
    reno = map_impact_item(
        _item(
            40,
            CampaignId="38996",
            CampaignName="OPPO ES",
            CatalogId="26650",
            CatalogItemId="5011100430",
            Name="OPPO Reno13 Pro 5G",
            CurrentPrice="59900.00",
            OriginalPrice="79900.00",
            DiscountPercentage="80",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-live",
        catalog_currency="EUR",
    )
    assert reno is not None
    assert reno[1]["newPrice"] == 599.0
    assert reno[1]["oldPrice"] == 799.0
    assert reno[1]["discount"] == 25
    assert reno[1]["currency"] == "EUR"
    assert reno[1]["priceScale"] == "major"

    charger = map_impact_item(
        _item(
            41,
            CampaignId="38996",
            CatalogId="26650",
            CurrentPrice="1490,00",
            OriginalPrice="1990.00",
            DiscountPercentage="",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-live",
        catalog_currency="EUR",
    )
    assert charger is not None
    assert charger[1]["newPrice"] == 14.9
    assert charger[1]["oldPrice"] == 19.9
    assert charger[1]["currency"] == "EUR"

    already = map_impact_item(
        _item(
            42,
            CampaignId="38996",
            CatalogId="26650",
            CurrentPrice="14.90",
            OriginalPrice="19.90",
            DiscountPercentage="50",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="26650",
        now=now,
        run_id="run-live",
        catalog_currency="EUR",
    )
    assert already is not None
    assert already[1]["newPrice"] == 14.9
    assert already[1]["oldPrice"] == 19.9
    assert already[1]["discount"] == 25

    mismatched = map_impact_item(
        _item(
            43,
            CurrentPrice="80",
            OriginalPrice="100",
            DiscountPercentage="50",
            Currency="EUR",
        ),
        market=_spain_market(),
        catalog_id="55",
        now=now,
        run_id="run-live",
    )
    assert mismatched is not None
    assert mismatched[1]["newPrice"] == 80
    assert mismatched[1]["discount"] == 20


def test_stored_cent_rows_and_html_entities_are_corrected_when_served():
    """/products, /home-feed, search, and detail all call prepare_public_product."""
    from services.public_product_service import is_usable_public_product, prepare_public_product

    reno = _served({})
    assert is_usable_public_product(reno, "es") is True
    assert reno["newPrice"] == 599.0
    assert reno["oldPrice"] == 799.0
    assert reno["discount"] == 25
    assert reno["currency"] == "EUR"
    assert reno["priceScale"] == "major"
    assert reno["description"] == "the buyer don't need to pay"
    assert "&#" not in reno["description"]
    assert reno["rating"] == 0

    again = prepare_public_product(reno, "es")
    assert again["newPrice"] == 599.0
    assert again["oldPrice"] == 799.0

    charger = _served({
        "id": "impact_38996_5051100478",
        "name": "OPPO SUPERVOOC 45W Charger",
        "fullTitle": "OPPO SUPERVOOC 45W Charger",
        "newPrice": 1490.0,
        "oldPrice": 1990.0,
        "description": "45W",
    })
    assert charger["newPrice"] == 14.9
    assert charger["oldPrice"] == 19.9

    earbuds = _served({"newPrice": 7900.0, "oldPrice": 0, "description": "Enco"})
    assert earbuds["newPrice"] == 79.0
    assert earbuds["discount"] == 0

    flagship = _served({"newPrice": 179900.0, "oldPrice": 0, "description": "Find X10"})
    assert flagship["newPrice"] == 1799.0
    kept = _served({
        "newPrice": 1799.0,
        "oldPrice": 0,
        "priceScale": "major",
        "description": "Find X10",
        "discount": 0,
    })
    assert kept["newPrice"] == 1799.0

    from_url = _served({
        "campaignId": "",
        "catalogId": "",
        "affiliateUrl": "https://oppoes.pxf.io/c/7309125/3254208/38996?prodsku=1&intsrc=APIG_26650",
        "description": "Phone",
    })
    assert from_url["newPrice"] == 599.0

    from_id = _served({
        "id": "impact_38996_5011100430",
        "campaignId": "",
        "catalogId": "",
        "affiliateUrl": "https://shop.example/item",
        "description": "Phone",
    })
    assert from_id["newPrice"] == 599.0

    revel = _served({
        "id": "impact_46934_ibiza",
        "name": "SEAT IBIZA",
        "fullTitle": "SEAT IBIZA",
        "description": "Suscripcion al mes",
        "store": "REVEL",
        "campaignId": "46934",
        "catalogId": "revel-es",
        "newPrice": 304,
        "oldPrice": 368,
        "discount": 90,
        "category": "automotive",
        "categoryGroup": "automotive",
    })
    assert revel["newPrice"] == 304
    assert revel["oldPrice"] == 368
    assert revel["currency"] == "EUR"
    assert revel["discount"] == 17
    assert revel["priceType"] == "monthly"
    assert revel["pricePeriod"] == "month"

    tractor = _served({
        "id": "impact_12108_tractor",
        "name": "High end 1404 agricultural tractor",
        "fullTitle": "High end 1404 agricultural tractor",
        "description": "the buyer don&#039;t need to pay",
        "store": "DHgate",
        "campaignId": "12108",
        "catalogId": "dhgate",
        "newPrice": 44193.97,
        "oldPrice": 0,
        "discount": 40,
        "currency": "USD",
        "currencyCode": "USD",
        "category": "garden",
        "categoryGroup": "garden",
    })
    assert tractor["newPrice"] == 44193.97
    assert tractor["currency"] == "USD"
    assert tractor["discount"] == 0
    assert tractor["description"] == "the buyer don't need to pay"

    large = _served({
        "id": "impact_12108_bulk",
        "name": "Bulk order",
        "fullTitle": "Bulk order",
        "description": "Bulk",
        "store": "DHgate",
        "campaignId": "12108",
        "catalogId": "dhgate",
        "newPrice": 50000,
        "oldPrice": 0,
        "discount": 15,
        "currency": "USD",
        "currencyCode": "USD",
        "category": "general",
        "categoryGroup": "general",
    })
    assert large["newPrice"] == 50000
    assert large["currency"] == "USD"
    assert large["discount"] == 0


def test_warranty_and_annual_prices_are_not_labeled_monthly():
    """The amount is monthly only when that amount is the monthly charge."""
    from services.public_product_service import prepare_public_product

    panel = prepare_public_product(
        {
            "id": "impact_12108_1005588417420259328",
            "name": "Lcd Display Panels for Huawei Mate 20 Pro LYA",
            "fullTitle": "Lcd Display Panels for Huawei Mate 20 Pro LYA",
            "description": (
                "product material : glass product size :6.39 inch product color : black "
                "quality warranty: 6 months; the screen don&#039;t come with frame"
            ),
            "image": "https://cdn.example/panel.jpg",
            "newPrice": 94.8,
            "oldPrice": 0,
            "currency": "USD",
            "store": "DHgate",
            "campaignId": "12108",
            "source": "impact_api",
            "status": "active",
            "visibleToUsers": True,
            "countryCode": "es",
            "country": "es",
            "shipsTo": ["es"],
            "availableCountries": ["es"],
            "category": "phones",
            "categoryGroup": "phones",
            "categoryConfidence": 0.9,
            "priceType": "monthly",
            "pricePeriod": "month",
        },
        "es",
    )
    assert panel["newPrice"] == 94.8
    assert panel["currency"] == "USD"
    assert panel["priceType"] is None
    assert panel["pricePeriod"] is None
    assert "&#" not in panel["description"]

    plus_annual = prepare_public_product(
        {
            "id": "impact_44028_Plus-Annual",
            "name": "Mulerun Plus (Annual)",
            "fullTitle": "Mulerun Plus (Annual)",
            "description": "Billed annually at $16/month. 150 daily trial credits; 2,000 paid credits per month",
            "image": "https://cdn.example/plus.jpg",
            "newPrice": 192,
            "oldPrice": 0,
            "currency": "USD",
            "store": "MuleRun",
            "campaignId": "44028",
            "source": "impact_api",
            "status": "active",
            "visibleToUsers": True,
            "countryCode": "es",
            "country": "es",
            "shipsTo": ["es"],
            "availableCountries": ["es"],
            "category": "general",
            "categoryGroup": "electronics",
            "categoryConfidence": 0.9,
        },
        "es",
    )
    assert plus_annual["newPrice"] == 192
    assert plus_annual["currency"] == "USD"
    assert plus_annual["priceType"] is None
    assert plus_annual["pricePeriod"] is None

    pro_annual = prepare_public_product(
        {
            **plus_annual,
            "id": "impact_44028_Pro-Annual",
            "name": "Mulerun Pro (Annual)",
            "fullTitle": "Mulerun Pro (Annual)",
            "description": "Billed annually at $160/month. 150 daily trial credits; 20,000 paid credits per month",
            "newPrice": 1920,
            "currency": "USD",
            "currencyCode": "USD",
            "store": "MuleRun",
            "campaignId": "44028",
            "priceType": "monthly",
            "pricePeriod": "month",
        },
        "es",
    )
    assert pro_annual["newPrice"] == 1920
    assert pro_annual["currency"] == "USD"
    assert pro_annual["priceType"] is None
    assert pro_annual["pricePeriod"] is None

    plus_monthly = prepare_public_product(
        {
            **plus_annual,
            "id": "impact_44028_Plus-Monthly",
            "name": "Mulerun Plus (Monthly)",
            "fullTitle": "Mulerun Plus (Monthly)",
            "description": "150 daily trial credits; 2,000 paid credits per month",
            "newPrice": 20,
            "currency": "USD",
            "store": "MuleRun",
            "campaignId": "44028",
        },
        "es",
    )
    assert plus_monthly["newPrice"] == 20
    assert plus_monthly["priceType"] == "monthly"
    assert plus_monthly["pricePeriod"] == "month"

    credits_only = prepare_public_product(
        {
            **plus_annual,
            "id": "impact_44028_credits",
            "name": "Mulerun Credits Top",
            "fullTitle": "Mulerun Credits Top",
            "description": "2,000 paid credits per month. No upper limit",
            "newPrice": 10,
            "currency": "USD",
            "store": "MuleRun",
            "campaignId": "44028",
        },
        "es",
    )
    assert credits_only["newPrice"] == 10
    assert credits_only["priceType"] is None
    assert credits_only["pricePeriod"] is None

    pro_monthly = prepare_public_product(
        {
            **plus_annual,
            "id": "impact_44028_Pro-Monthly",
            "name": "Mulerun Pro (Monthly)",
            "fullTitle": "Mulerun Pro (Monthly)",
            "description": "150 daily trial credits; 20,000 paid credits per month",
            "newPrice": 200,
            "currency": "USD",
            "store": "MuleRun",
            "campaignId": "44028",
            "priceType": None,
            "pricePeriod": None,
        },
        "es",
    )
    assert pro_monthly["newPrice"] == 200
    assert pro_monthly["currency"] == "USD"
    assert pro_monthly["priceType"] == "monthly"
    assert pro_monthly["pricePeriod"] == "month"

    def _one_time(name: str, description: str, price: float, store: str, campaign: str) -> dict:
        return prepare_public_product(
            {
                "id": f"impact_{campaign}_scan",
                "name": name,
                "fullTitle": name,
                "description": description,
                "image": "https://cdn.example/item.jpg",
                "newPrice": price,
                "oldPrice": 0,
                "currency": "USD",
                "store": store,
                "campaignId": campaign,
                "source": "impact_api",
                "status": "active",
                "visibleToUsers": True,
                "countryCode": "es",
                "country": "es",
                "shipsTo": ["es"],
                "availableCountries": ["es"],
                "category": "fashion",
                "categoryGroup": "fashion",
                "categoryConfidence": 0.9,
                "priceType": "monthly",
                "pricePeriod": "month",
            },
            "es",
        )

    badge = _one_time(
        "Lumibricks Birthday Badge",
        "A gift for the birthday month",
        9.99,
        "Lumibricks",
        "18359",
    )
    assert badge["newPrice"] == 9.99
    assert badge["currency"] == "USD"
    assert badge["priceType"] is None
    assert badge["pricePeriod"] is None

    for name, description in (
        ("K1085 shawl", "Soft layer for the warmer months"),
        ("K1345 scarf", "Light wrap for the colder months"),
        ("K1400 shawl", "Worn through the winter months"),
        ("WOZK sweater", "Layer for the autumn and winter months"),
    ):
        row = _one_time(name, description, 18.5, "DHgate", "12108")
        assert row["newPrice"] == 18.5
        assert row["currency"] == "USD"
        assert row["priceType"] is None, name
        assert row["pricePeriod"] is None, name

    for name, price in (
        ("Citroen C3 Aircross", 386),
        ("Hyundai Santa Fe", 698),
    ):
        car = prepare_public_product(
            {
                "id": f"impact_46934_{name}",
                "name": name,
                "fullTitle": name,
                "description": "Car subscription. Warranty: 6 months.",
                "image": "https://cdn.example/car.jpg",
                "newPrice": price,
                "oldPrice": 0,
                "currency": "EUR",
                "store": "REVEL",
                "campaignId": "46934",
                "source": "impact_api",
                "status": "active",
                "visibleToUsers": True,
                "countryCode": "es",
                "country": "es",
                "shipsTo": ["es"],
                "availableCountries": ["es"],
                "category": "automotive",
                "categoryGroup": "automotive",
                "categoryConfidence": 0.9,
            },
            "es",
        )
        assert car["newPrice"] == price
        assert car["currency"] == "EUR"
        assert car["priceType"] == "monthly"
        assert car["pricePeriod"] == "month"


def test_unconverted_oppo_cents_are_not_locked_as_major():
    from importers.impact_prices import present_stored_catalog, storage_patch

    missed = {
        "id": "impact_38996_missed",
        "campaignId": "38996",
        "catalogId": "26650",
        "store": "OPPO",
        "newPrice": 2000,
        "oldPrice": 0,
        "currency": "EUR",
        "description": "the buyer don&#039;t need to pay",
    }
    served = present_stored_catalog(missed)
    assert served["newPrice"] == 2000
    assert served.get("priceScale") != "major"
    patch = storage_patch(missed)
    assert "priceScale" not in patch
    assert "newPrice" not in patch
    assert patch["description"] == "the buyer don't need to pay"

    shelf = present_stored_catalog({**missed, "newPrice": 1799, "description": "Find X10"})
    assert shelf["newPrice"] == 1799
    assert shelf.get("priceScale") != "major"
    assert "priceScale" not in storage_patch({**missed, "newPrice": 1799, "description": "Find X10"})

    converted = present_stored_catalog({**missed, "newPrice": 59900, "oldPrice": 79900, "description": "Phone"})
    assert converted["newPrice"] == 599
    assert converted["oldPrice"] == 799
    assert converted["priceScale"] == "major"
    written = storage_patch({**missed, "newPrice": 59900, "oldPrice": 79900, "description": "Phone"})
    assert written["newPrice"] == 599
    assert written["priceScale"] == "major"


def test_coupon_text_is_unescaped_for_the_app():
    from repositories.coupon_repository import CouponRepository

    repo = CouponRepository.__new__(CouponRepository)
    coupon = repo._normalize({
        "title": "10% off Women&#039;s",
        "store": "DHgate",
        "description": "the buyer don&#039;t need to pay &amp; ship",
        "discount_label": "Women&#039;s",
        "source": "impact",
        "code": None,
    })
    assert coupon["title"] == "10% off Women's"
    assert coupon["description"] == "the buyer don't need to pay & ship"
    assert "&#" not in coupon["title"]
    assert "&#" not in coupon["description"]
    assert coupon["code"] is None


def test_catalog_priority_env_can_put_usd_first():
    usd = {"Id": "usd", "Currency": "USD", "ServiceAreas": "WORLDWIDE", "NumberOfItems": 1000}
    eur = {"Id": "eur", "Currency": "EUR", "ServiceAreas": ["SPAIN"], "NumberOfItems": 10}
    entries = [
        ({"CampaignId": "1"}, _spain_market(), usd),
        ({"CampaignId": "2"}, _spain_market(), eur),
    ]
    default_order = [row[2]["Id"] for row in order_catalog_work(entries, _settings())]
    assert default_order == ["eur", "usd"]
    usd_first = [row[2]["Id"] for row in order_catalog_work(entries, _settings(catalog_priority=("USD",)))]
    assert usd_first == ["usd", "eur"]


def test_prodirect_spain_qualifies_only_the_verified_euro_feed_and_resumes_after_partial_page():
    from urllib.parse import quote

    specs = [
        ("3017620422003", "38"), ("036000291452", "39"),
        ("4006381333931", "40"), ("5901234123457", "41"),
        ("5012345678900", "42"),
    ]
    items = []
    for i, (gtin, size) in enumerate(specs, start=1):
        variant = f"5157031185634{i}"
        target = f"https://www.prodirectsport.es/products/example-academy?variant={variant}"
        items.append(_item(
            i, CampaignId="27940", CampaignName="ProDirect Sport ES", CatalogId="39300",
            CatalogItemId=f"Exact-{i}", Name="Nike Academy botas", Manufacturer="Nike",
            ImageUrl="https://cdn.shopify.com/s/files/1/0781/2900/4760/files/asset.png",
            AdditionalImageUrls=[], Url="https://prodirectsportes.pxf.io/c/example?u=" + quote(target, safe=""),
            StockAvailability="Y", Currency="EUR", CurrentPrice="32.00", OriginalPrice="99.00",
            Gtin=gtin, Size=size,
        ))
    def client():
        return _Api(
            campaigns=[{"CampaignId":"27940","CampaignName":"ProDirect Sport ES","ContractStatus":"Active"}],
            catalogs=[
                {"Id":"39300","CampaignId":"27940","Currency":"EUR","ServiceAreas":["ES"]},
                {"Id":"39301","CampaignId":"27940","Currency":"USD","ServiceAreas":["US"]},
            ],
            items={"39300": items, "39301":[_item(99)]},
        )
    db = _Store()
    a = client()
    first = _run(a, db, settings=_settings(max_items=3,page_size=2))
    assert a.item_pages() == ["1", "2"]
    assert first["counts"]["imported"] == 3
    assert {r["size"] for r in _products(db).values()} == {"38", "39", "40"}
    assert all(r["newPrice"] == 32 and r["oldPrice"] == 0 and r["finalPriceInStore"] for r in _products(db).values())
    cursor = db.docs[("import_state", "prodirect_es_catalog_cursor")]
    assert (cursor["page"],cursor["skip"]) == (2,1)
    b = client()
    second = _run(b, db, settings=_settings(max_items=3,page_size=2))
    assert b.item_pages() == ["2","3"]
    assert second["counts"]["imported"] == 2
    assert {r["size"] for r in _products(db).values()} == {"38","39","40","41","42"}
    assert not any(r.get("isExpired") for r in _products(db).values())
    cursor = db.docs[("import_state", "prodirect_es_catalog_cursor")]
    assert (cursor["page"],cursor["skip"]) == (1,0)


def test_scheduled_prodirect_sweep_does_not_touch_other_merchants():
    mock = _Api(
        campaigns=[{
            "CampaignId": "38996", "CampaignName": "OPPO ES", "ContractStatus": "Active",
            "ShippingRegions": ["ES"],
        }],
        catalogs=[{"Id": "1", "CampaignId": "38996", "Currency": "EUR"}],
        items={"1": [_item(1)]},
    )
    store = _Store()
    with pytest.raises(ImpactApiError, match=r"404.*Campaigns/27940"):
        _run(mock, store, only_prodirect=True)
    assert not _products(store)
    assert [path for path, _params in mock.calls] == ["/Campaigns/27940"]


def test_scheduled_prodirect_uses_exact_program_catalog_and_items_only():
    from urllib.parse import quote

    target = "https://www.prodirectsport.es/products/example-academy?variant=51570311856341"
    item = _item(
        1, CampaignId="27940", CampaignName="ProDirect Sport ES", CatalogId="39300",
        CatalogItemId="Exact-1", ImageUrl="https://cdn.shopify.com/s/files/1/0781/2900/4760/files/asset.png",
        AdditionalImageUrls=[], Url="https://prodirectsportes.pxf.io/c/example?u=" + quote(target, safe=""),
        StockAvailability="Y", Currency="EUR", CurrentPrice="32.00", Gtin="197593721396", Size="38",
    )
    mock = _Api(
        campaigns=[{"CampaignId":"27940","ContractStatus":"Active"}],
        catalogs=[{"Id":"39300","CampaignId":"27940","Currency":"EUR","ServiceAreas":["ES"],"Status":"ACTIVE"}],
        items={"39300":[item]},
    )
    store = _Store()
    result = _run(mock, store, only_prodirect=True)
    assert result["counts"]["imported"] == 1
    assert result["counts"]["expired"] == 0
    assert result["counts"]["coupons"] == 0
    assert [path for path, _params in mock.calls] == [
        "/Campaigns/27940", "/Catalogs", "/Catalogs/39300/Items",
    ]
    listed = mock.calls[1][1]
    assert listed.get("CampaignId") == "27940"
    assert listed.get("Page") == "1"
    assert "IrVersion" not in listed
    assert all("IrVersion" not in params for _path, params in mock.calls)
    assert not any(path == "/Catalogs/39300" for path, _params in mock.calls)


def test_scheduled_prodirect_ignores_a_second_catalog_from_the_same_program():
    from urllib.parse import quote

    target = "https://www.prodirectsport.es/products/example-academy?variant=51570311856341"
    item = _item(
        1, CampaignId="27940", CampaignName="ProDirect Sport ES", CatalogId="39300",
        CatalogItemId="Exact-1", ImageUrl="https://cdn.shopify.com/s/files/1/0781/2900/4760/files/asset.png",
        AdditionalImageUrls=[], Url="https://prodirectsportes.pxf.io/c/example?u=" + quote(target, safe=""),
        StockAvailability="Y", Currency="EUR", CurrentPrice="32.00", Gtin="197593721396", Size="38",
    )
    other = _item(2, CampaignId="27940", CatalogId="39301", CatalogItemId="Other-1", Currency="USD")
    mock = _Api(
        campaigns=[{"CampaignId":"27940","ContractStatus":"Active"}],
        catalogs=[
            {"Id":"39301","CampaignId":"27940","Currency":"USD","ServiceAreas":["US"],"Status":"ACTIVE"},
            {"Id":"39300","CampaignId":"27940","Currency":"EUR","ServiceAreas":["ES"],"Status":"ACTIVE"},
        ],
        items={"39300":[item], "39301":[other]},
    )
    store = _Store()
    result = _run(mock, store, only_prodirect=True)
    assert result["counts"]["imported"] == 1
    assert list(_products(store)) == ["impact_27940_Exact-1"]
    assert not any(path == "/Catalogs/39301/Items" for path, _params in mock.calls)
    assert not any(path == "/Catalogs/39300" for path, _params in mock.calls)


def test_scheduled_prodirect_does_not_substitute_another_catalog_id():
    mock = _Api(
        campaigns=[{"CampaignId":"27940","ContractStatus":"Active"}],
        catalogs=[{"Id":"39301","CampaignId":"27940","Currency":"EUR","ServiceAreas":["ES"],"Status":"ACTIVE"}],
        items={"39301":[_item(1, CampaignId="27940", CatalogId="39301")]},
    )
    with pytest.raises(ImpactApiError, match="not in the partner catalog list"):
        _run(mock, _Store(), only_prodirect=True)
    assert [path for path, _params in mock.calls] == ["/Campaigns/27940", "/Catalogs"]


def test_impact_http_error_reports_the_message_without_credentials():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"Message": f"catalog 39300 refused token {TOKEN} sid {SID}"},
        )

    settings = _settings()
    with ImpactClient(settings, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ImpactApiError) as caught:
            client.get_json("/Catalogs/39300")
    text = _public_error(caught.value, settings)
    assert text.startswith("ImpactApiError: Impact API status 400 for /Catalogs/39300: catalog 39300 refused")
    assert TOKEN not in text
    assert SID not in text
    assert "[redacted]" in text



def test_currency_quarantined_campaign_is_not_read_or_expired():
    old_id = "impact_18359_54873175556437"
    store = _Store()
    old = {"source": "impact_api", "campaignId": "18359", "visibleToUsers": True,
           "currency": "EUR", "newPrice": 29.99, "impactMissStreak": 1}
    store.docs[("products", old_id)] = dict(old)
    store.docs[("import_state", "impact_campaign_18359")] = {"ids": [old_id]}
    api = _Api(
        campaigns=[{"CampaignId": "18359", "CampaignName": "Big Bat Box",
                    "ShippingRegions": ["SPAIN"], "AdvertiserId": "b"}],
        catalogs=[{"Id": "77", "CampaignId": "18359", "Currency": "EUR"}],
        items={"77": [_item(1, CampaignId="18359", CatalogItemId="54873175556437")]},
    )
    result = _run(api, store)
    assert result["counts"]["imported"] == 0
    assert result["counts"]["expired"] == 0
    assert store.docs[("products", old_id)] == old
    assert not any(path in {"/Catalogs", "/Catalogs/77/Items"} for path, _ in api.calls)


def test_worldwide_campaign_spain_feed_cannot_escape_spain():
    api = _Api(
        campaigns=[{"CampaignId": "1", "CampaignName": "Worldwide merchant",
                    "ShippingRegions": ["WORLDWIDE"]}],
        catalogs=[{"Id": "spain", "CampaignId": "1", "Currency": "EUR",
                   "ServiceAreas": ["SPAIN"]}],
        items={"spain": [_item(1, CampaignId="1", CatalogId="spain", CatalogItemId="ES-ONLY")]},
    )
    store = _Store()
    result = _run(api, store)
    offer = _products(store)["impact_1_ES-ONLY"]
    assert result["counts"]["imported"] == 1
    assert offer["countryCode"] == "es"
    assert offer["availableCountries"] == offer["shipsTo"] == ["es"]
    assert item_available_for_country(offer, "es")
    assert not item_available_for_country(offer, "fr")
    assert not item_available_for_country(offer, "us")


def test_variant_quarantine_does_not_skip_the_rest_of_flextail_catalog():
    known = "10025764192503"
    api = _Api(
        campaigns=[{"CampaignId": "47696", "CampaignName": "FLEXTAIL",
                    "ShippingRegions": ["UNITED_STATES"]}],
        catalogs=[{"Id": "55", "CampaignId": "47696", "Currency": "USD",
                   "ServiceAreas": ["UNITED_STATES"]}],
        items={"55": [
            _item(1, CampaignId="47696", CatalogItemId=known, Currency="USD"),
            _item(2, CampaignId="47696", CatalogItemId="other", Currency="USD"),
        ]},
    )
    store = _Store()
    result = _run(api, store, settings=_settings(target_country="us"))
    assert result["counts"]["imported"] == 1
    assert "impact_47696_" + known not in _products(store)
    assert _products(store)["impact_47696_other"]["priceConfidence"] == "approximate"
