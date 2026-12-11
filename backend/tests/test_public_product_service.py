import asyncio

from core.image_validator import filter_valid_images_sync
from services.public_product_service import (
    is_usable_public_product,
    prepare_public_product,
)
from utils.market_filter import item_available_for_country, normalize_item_market_fields


def _active_global_product() -> dict:
    return {
        "id": "impact_product",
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


def test_explicit_global_availability_is_accepted_in_strict_market_mode():
    item = normalize_item_market_fields(_active_global_product(), fallback_country="es")

    assert item["isExplicitlyGlobal"] is True
    assert item_available_for_country(item, "es") is True
    assert item_available_for_country(item, "fr") is True


def test_public_preparation_preserves_stored_catalog_status(monkeypatch):
    raw = _active_global_product()

    def fake_normalize(item, *, fallback_country):
        return {**item, "status": "needs_market_review", "visibleToUsers": False}

    monkeypatch.setattr(
        "services.public_product_service.normalize_product",
        fake_normalize,
    )

    prepared = prepare_public_product(raw, "es")

    assert prepared["status"] == "active"
    assert prepared["visibleToUsers"] is True
    assert is_usable_public_product(prepared, "es") is True


def test_needs_review_is_publicly_eligible_but_quarantined_is_not():
    needs_review = prepare_public_product(
        {**_active_global_product(), "status": "needs_review"},
        "es",
    )
    quarantined = {
        **needs_review,
        "status": "quarantined",
        "trustStatus": "quarantined",
    }

    assert is_usable_public_product(needs_review, "es") is True
    assert is_usable_public_product(quarantined, "es") is False


def test_inactive_products_are_not_publicly_eligible():
    inactive = prepare_public_product(
        {**_active_global_product(), "active": False},
        "es",
    )
    inactive_alias = prepare_public_product(
        {**_active_global_product(), "isActive": False},
        "es",
    )

    assert is_usable_public_product(inactive, "es") is False
    assert is_usable_public_product(inactive_alias, "es") is False


def test_sync_image_filter_does_not_block_an_active_event_loop():
    async def invoke():
        return filter_valid_images_sync(
            ["https://example.com/one.jpg", "invalid"],
            max_images=3,
        )

    assert asyncio.run(invoke()) == ["https://example.com/one.jpg"]


def test_sync_image_filter_does_not_contact_hosts(monkeypatch):
    import core.image_validator as image_validator

    async def _boom(url):
        raise AssertionError(f"image host was contacted: {url}")

    monkeypatch.setattr(image_validator, "_url_alive", _boom)
    assert filter_valid_images_sync(
        ["https://cdn.example/a.jpg", "not-a-url", "https://cdn.example/b.jpg"],
        max_images=3,
    ) == ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"]


def test_unknown_missing_or_contradictory_geography_does_not_inherit_the_viewer_market():
    from services.listing_snapshot import slim_product

    sample = _active_global_product()
    variants = [
        {"countryCode": "esx", "country": "esx"},
        {"countryCode": None, "country": None},
        {"countryCode": "es", "country_code": "us", "country": "es"},
        {"countryCode": "global", "country": "global", "isExplicitlyGlobal": True},
        {"countryCode": "global", "country": "global", "shipsTo": ["ESPAÑA?"]},
        {"countryCode": "global", "country": "global", "available_countries": ["global"]},
    ]
    for props in variants:
        raw = {**sample, "availableCountries": [], "shipsTo": [], **props}
        for market in ("es", "us"):
            assert not is_usable_public_product(prepare_public_product(raw, market), market)
            assert not is_usable_public_product(prepare_public_product(slim_product(raw), market), market)


def test_shipping_only_and_pickup_only_cases_keep_their_destinations_through_snapshot():
    from services.listing_snapshot import slim_product

    raw = _active_global_product()
    raw.update(availableCountries=[], shipsTo="usa, invalid", currency="USD")
    lightweight = slim_product(raw)
    assert is_usable_public_product(prepare_public_product(lightweight, "us"), "us")
    assert not is_usable_public_product(prepare_public_product(lightweight, "es"), "es")
    pickup = {**raw, "countryCode": "es", "country": "es", "seller_country_code": "us",
              "pickup_only": True}
    assert not is_usable_public_product(prepare_public_product(slim_product(pickup), "es"), "es")


def test_active_label_cannot_override_trust_or_explicit_public_visibility():
    raw = _active_global_product()
    for props in ({"trustStatus": "quarantined"}, {"publicVisible": False}):
        item = prepare_public_product({**raw, **props}, "es")
        assert not is_usable_public_product(item, "es")


def test_unavailable_offer_is_hidden_even_after_snapshot_compaction():
    from services.listing_snapshot import slim_product
    from services.public_product_service import public_product_exclusion_reason

    sample = _active_global_product()
    for stock in ("Sold out", "https://schema.org/OutOfStock", False, 0, "N"):
        raw = {**sample, "stockAvailability": stock}
        for source in (raw, slim_product(raw)):
            prepared = prepare_public_product(source, "es")
            assert public_product_exclusion_reason(prepared, "es") == "out_of_stock"

    raw = {**sample, "stockAvailability": "Unknown"}
    assert is_usable_public_product(prepare_public_product(slim_product(raw), "es"), "es")


def test_unqualified_ezy_travel_kit_is_held_without_blocking_other_flextail_skus():
    from services.listing_snapshot import slim_product
    from services.public_product_service import public_product_exclusion_reason

    raw = {
        **_active_global_product(),
        "id": "impact_47696_10025764192503", "campaignId": "47696",
        "source": "impact_api", "name": "EZY TRAVEL KIT", "currency": "USD",
        "newPrice": 29.99, "priceConfidence": "confirmed",
        "priceAccuracy": "catalog", "finalPriceInStore": False,
    }
    product = prepare_public_product(slim_product(raw), "us")
    assert product["priceConfidence"] == "approximate"
    assert product["priceAccuracy"] == "estimated"
    assert product["finalPriceInStore"] is True
    assert public_product_exclusion_reason(product, "us") == "merchant_variant_unverified"
    other = {**raw, "id": "impact_47696_another_offer", "name": "Other item"}
    assert is_usable_public_product(prepare_public_product(slim_product(other), "us"), "us")


def test_alert_price_requires_actual_currency_destination_and_visibility():
    from services.public_product_service import alert_price_quote

    sample = {**_active_global_product(), "source": "merchant", "currency": "USD"}
    assert alert_price_quote(sample, "us", "USD") == (17.32, "USD")
    assert alert_price_quote(sample, "es", "EUR") is None
    assert alert_price_quote(sample, "us", "EUR") is None
    assert alert_price_quote(sample, "", "USD") is None
    assert alert_price_quote({**sample, "currency": None}, "us", "USD") is None
    assert alert_price_quote({**sample, "publicVisible": False}, "us", "USD") is None
    assert alert_price_quote({**sample, "stockAvailability": "Sold out"}, "us", "USD") is None
    assert alert_price_quote({**sample, "isExpired": True}, "us", "USD") is None


def test_non_impact_offers_need_explicit_market_currency():
    for market, expected, wrong in (("es", "EUR", "USD"), ("us", "USD", "EUR")):
        row = {
            "id": "merchant-model", "title": "Exact model", "store": "Merchant",
            "source": "merchant_api", "image": "https://example.com/image.jpg",
            "newPrice": 19.95, "country": market, "status": "active",
            "visibleToUsers": True,
        }
        for invalid in ({}, {"currency": wrong}, {"currency": expected, "currencyCode": wrong}):
            assert not is_usable_public_product(prepare_public_product({**row, **invalid}, market), market)
        clean = prepare_public_product({**row, "currency": expected}, market)
        assert clean["currency"] == expected
        assert is_usable_public_product(clean, market)


def test_correct_dollar_currency_cannot_rescue_wrong_lumibricks_variant():
    from importers.impact_prices import impact_campaign_price_quarantined
    from services.public_product_service import alert_price_quote, public_product_exclusion_reason

    for sku in ("15470049558764_67847844462828", "15470145077484_67848071905516"):
        raw = {
            **_active_global_product(),
            "id": f"impact_17189_shopify_US_{sku}",
            "source": "impact_api",
            "store": "Lumibricks",
            "currency": "USD",
        }
        prepared = prepare_public_product(raw, "us")
        assert public_product_exclusion_reason(prepared, "us") == "merchant_variant_unverified"
        assert alert_price_quote(raw, "us", "USD") is None
        assert impact_campaign_price_quarantined(None, raw["id"])
    assert impact_campaign_price_quarantined("17189")
    assert not impact_campaign_price_quarantined("117189")
