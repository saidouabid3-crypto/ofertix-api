import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services import price_history_collector_service as history
from services import price_refresh_service as refresh
from services import product_sync_worker as sync


def meta(amount, currency, prefix="product"):
    return (
        f'<meta content="{amount}" property="{prefix}:price:amount">'
        f'<meta property="{prefix}:price:currency" content="{currency}">'
    )


@pytest.mark.parametrize("html", [
    "Delivery 4.99; save 19.95",
    '<meta property="product:price:amount" content="19.95">',
    meta("19.95", "USD"),
    meta("19.95", "EUR") + meta("9.95", "EUR"),
    meta("19.95", "EUR") + meta("19.95", "USD", "og"),
    meta("19.95", "EUR") + meta("29.95", "EUR", "og"),
    meta("19.95 for members", "EUR"),
])
def test_refresh_does_not_infer_a_price_or_exchange_money(html):
    assert refresh.extract_price(html, expected_currency="EUR") is None


def test_refresh_reads_one_consistent_explicit_price():
    html = "Delivery 4.99" + meta("19,95", "EUR") + meta("19.95", "EUR", "og")
    assert refresh.extract_price(html, expected_currency="EUR") == 19.95


@pytest.mark.parametrize("status,media", [(302, "text/html"), (200, "application/json")])
def test_fetch_rejects_redirects_and_non_product_page_responses(monkeypatch, status, media):
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock()
    client.get.return_value = SimpleNamespace(status_code=status, headers={"content-type": media},
                                             text=meta("1", "EUR"))
    monkeypatch.setattr(refresh.httpx, "Client", Mock(return_value=client))
    monkeypatch.setattr(refresh, "assert_public_http_url", lambda url: url)
    assert refresh.fetch_public_price("https://store.example/item", expected_currency="EUR", expected_offer={"sku": "SKU-1"}) is None
    assert client.get.call_count == 1


def test_refresh_updates_only_same_currency_source_and_leaves_partner_feed_alone(monkeypatch):
    def row(id_, currency, **other):
        return SimpleNamespace(
            id=id_, reference=Mock(), to_dict=lambda: {
                "productUrl": "https://store.example/item", "currency": currency, "newPrice": 25, "sku": "SKU-1", **other,
            },
        )

    valid = row("valid", "EUR")
    wrong = row("wrong", "USD")
    no_currency = row("missing", "")
    impact = row("impact_18359_54873175556437", "EUR")
    db = Mock()
    db.collection.return_value.limit.return_value.stream.return_value = [valid, wrong, no_currency, impact]
    monkeypatch.setattr(refresh, "db", db)
    fetch = Mock(side_effect=lambda url, expected_currency, expected_offer: refresh.extract_exact_offer_price(
        structured("SKU-1"), expected_currency=expected_currency, expected_offer=expected_offer,
    ))
    monkeypatch.setattr(refresh, "fetch_public_price", fetch)
    report = refresh.refresh_batch()
    assert report == {"checked": 4, "updated": 1, "stale": 2, "errors": 0}
    assert valid.reference.update.call_args.args[0]["newPrice"] == 19.95
    assert valid.reference.update.call_args.args[0]["livePriceCurrency"] == "EUR"
    for rejected in (wrong, no_currency):
        assert "newPrice" not in rejected.reference.update.call_args.args[0]
    impact.reference.update.assert_not_called()
    assert fetch.call_count == 2


@pytest.mark.asyncio
async def test_sync_does_not_overwrite_listing_from_old_unscoped_prices(monkeypatch):
    monkeypatch.setattr(sync, "filter_valid_images", AsyncMock(return_value=[]))
    for key in ("livePrice", "scrapedPrice"):
        patch = await sync._sync_single_product(
            "p1", {"name": "Product", "currency": "USD", "newPrice": 25, key: 12},
        )
        assert patch["isExpired"] is False
        assert not {"newPrice", "previousPrice", "priceDropPercent"} & patch.keys()


def test_history_neither_writes_bad_currency_nor_saves_oppo_cents_as_euros(monkeypatch):
    database = Mock()
    monkeypatch.setattr(history, "db", database)
    service = history.PriceHistoryCollectorService()
    for pid, row in [
        ("impact_18359_54873175556437", {"currency": "EUR", "newPrice": 29.99}),
        ("other", {"newPrice": 19.95}),
        ("conflict", {"currency": "EUR", "priceCurrency": "USD", "newPrice": 29.99}),
        ("nan", {"currency": "USD", "newPrice": float("nan")}),
    ]:
        assert service.record(product_id=pid, data=row)["skipped"]
    database.collection.assert_not_called()
    use = database.collection.return_value
    row = {"source": "impact_api", "currency": "EUR", "newPrice": 1490}
    assert service.record(product_id="impact_38996_5051100478", data=row)["price"] == 14.90
    assert use.document.call_args.args[0].endswith("_EUR_1490")
    doc = use.document.return_value.set.call_args.args[0]
    assert doc["currency"] == "EUR"
    assert doc["price"] == 14.90


def structured(sku, *, price="19.95", currency="EUR", stock="InStock", offer_type="Offer", **product_fields):
    return '<script type="application/ld+json">' + json.dumps({
        "@context": "https://schema.org", "@graph": [
            {
                "@type": "Product", "sku": sku, **product_fields,
                "offers": {
                    "@type": offer_type, "price": price, "priceCurrency": currency,
                    "availability": "https://schema.org/" + stock,
                },
            },
        ],
    }) + "</script>"


def test_exact_variant_quote_does_not_use_page_level_bundle_metadata():
    html = meta("5.00", "EUR") + structured("COMPONENT", price="5.00") + structured("KIT")
    assert refresh.extract_exact_offer_price(
        html, expected_currency="EUR", expected_offer={"sku": "KIT"},
    ) == 19.95


@pytest.mark.parametrize("html", [
    meta("19.95", "EUR"),
    structured("KIT-OTHER"),
    structured("KIT", stock="OutOfStock"),
    structured("KIT", stock="PreOrder"),
    structured("KIT", offer_type="AggregateOffer"),
    structured("KIT", currency="USD"),
    structured("KIT") + structured("KIT", price="20"),
    structured("KIT", gtin13="1234567890123"),
])
def test_refresh_will_not_certify_an_ambiguous_or_unbuyable_offer(html):
    assert refresh.extract_exact_offer_price(
        html, expected_currency="EUR",
        expected_offer={"sku": "KIT", "gtin": "4006381333931"},
    ) is None


def test_gtin_match_still_requires_the_right_exact_market():
    page = structured("KIT", currency="USD", gtin13="4006381333931")
    assert refresh.extract_exact_offer_price(
        page, expected_currency="USD", expected_offer={"gtin": "4006381333931"},
    ) == 19.95
    assert refresh.extract_exact_offer_price(page, expected_currency="EUR", expected_offer={"gtin": "4006381333931"}) is None
    assert refresh.extract_exact_offer_price(page, expected_currency="USD", expected_offer={}) is None
