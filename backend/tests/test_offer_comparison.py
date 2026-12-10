from datetime import datetime, timezone

import pytest

from services.offer_comparison import canonical_gtin, compare_spain_quotes

GTIN = "4006381333931"
NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


def quote(**changes):
    return {
        "gtin": GTIN, "country": "ES", "postalCode": "08290", "currency": "EUR",
        "condition": "new", "priceType": "one_time", "inStock": True, "taxIncluded": True,
        "source": "merchant_checkout", "verifiedAt": "2026-12-09T14:00:00Z",
        "merchantId": "supplier-a", "offerId": "a", "price": "14.90", "shipping": "4",
        "fees": "0", **changes,
    }


def compare(*rows):
    return compare_spain_quotes(GTIN, rows, postal_code="08290", now=NOW)


def test_comparison_ranks_total_not_catalog_price_and_dedupes_a_seller():
    result = compare(quote(), quote(merchantId="Supplier-B", offerId="b", price="17.95", shipping="0"),
                     quote(merchantId="supplier-B", offerId="duplicate", price="18.95", shipping="0"))
    assert result["status"] == "comparable"
    assert result["bestOfferId"] == "b"
    assert [r["totalCents"] for r in result["offers"]] == [1795, 1890]


def test_single_merchant_does_not_make_a_cheapest_claim():
    result = compare(quote(), quote(offerId="a2", shipping="0"))
    assert result["status"] == "single_offer"
    assert result["bestOfferId"] is None
    assert result["offers"][0]["offerId"] == "a2"


@pytest.mark.parametrize("changes", [
    {"currency": "USD"}, {"country": "FR"}, {"postalCode": "08001"}, {"priceType": "monthly"},
    {"shipping": None}, {"fees": None}, {"price": "nan"}, {"price": True}, {"price": "14.901"},
    {"condition": "refurbished"}, {"inStock": False}, {"taxIncluded": False},
    {"source": "impact_catalog_api"}, {"verifiedAt": "2026-12-07T14:00:00Z"},
    {"verifiedAt": "2026-12-09T15:01:00Z"}, {"gtin": "4006381333948"},
])
def test_unverified_or_incomparable_quotes_cannot_win(changes):
    assert compare(quote(**changes))["status"] == "no_verified_offers"


def test_gtin_verifies_checksum_and_normalizes_padded_variants():
    assert canonical_gtin(GTIN) == canonical_gtin("0" + GTIN) == "0" + GTIN
    assert canonical_gtin("4006381333939") is None
    assert canonical_gtin("00000000") is None
    assert canonical_gtin("5051100478") is None
    assert canonical_gtin(int(GTIN)) is None


def test_equal_totals_do_not_claim_one_seller_is_cheaper():
    result = compare(quote(), quote(merchantId="seller-b", offerId="b", price="18.90", shipping=0))
    assert result["status"] == "comparable"
    assert result["bestOfferId"] is None
    assert set(result["bestOfferIds"]) == {"a", "b"}
