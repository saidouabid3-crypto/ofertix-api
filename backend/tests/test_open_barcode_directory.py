import httpx
import pytest

from services import open_food_facts as directory


CODE = "3760044183738"
BEAUTY = "world.openbeautyfacts.org"
PET = "world.openpetfoodfacts.org"
OTHER = "world.openproductsfacts.org"


def mock_upstream(monkeypatch, responses):
    calls = []

    def get(url, **kwargs):
        request = httpx.Request("GET", url, params=kwargs["params"])
        assert kwargs["follow_redirects"] is False
        assert "ALVENOOK" in kwargs["headers"]["User-Agent"]
        assert kwargs["timeout"] <= 4.0
        calls.append(request)
        status, body, headers = responses[len(calls) - 1]
        return httpx.Response(status, json=body, headers=headers, request=request)

    monkeypatch.setattr(directory.httpx, "get", get)
    return calls


@pytest.mark.parametrize(("host", "kind", "source"), [
    (BEAUTY, "beauty", "Open Beauty Facts"),
    (PET, "petfood", "Open Pet Food Facts"),
    (OTHER, "product", "Open Products Facts"),
])
def test_universal_lookup_follows_only_documented_catalog_and_extracts_name(monkeypatch, host, kind, source):
    calls = mock_upstream(monkeypatch, [
        (302, {}, {"location": f"https://{host}/api/v3/product/{CODE}"}),
        (200, {"code": CODE, "product": {"product_name_es": "Producto",
                                         "product_name": "Product", "brands": "Brand, Other",
                                         "price": 1.99, "image_url": "https://example.net/image.jpg"}}, {}),
    ])
    record = directory.lookup_barcode(CODE)
    assert record == {"name": "Producto", "brand": "Brand", "source": source,
                      "sourceUrl": f"https://{host}/product/{CODE}"}
    assert [request.url.host for request in calls] == [directory._FOOD_HOST, host]
    assert [request.url.params["product_type"] for request in calls] == ["all", kind]
    assert calls[1].url.path.endswith("/" + CODE)


def test_food_without_redirect_and_equivalent_padding(monkeypatch):
    calls = mock_upstream(monkeypatch, [
        (200, {"product": {"code": "0036000291452", "product_name_es": " ",
                           "product_name": "Food", "product_type": "food"}}, {}),
    ])
    assert directory.lookup_barcode("036000291452")["source"] == "Open Food Facts"
    assert len(calls) == 1


@pytest.mark.parametrize("status,body,headers", [
    (302, {}, {"location": "https://example.net/product"}),
    (302, {}, {"location": "http://world.openbeautyfacts.org/product"}),
    (404, {}, {}),
    (429, {}, {}),
    (200, {"product": {"code": "3760044183739", "product_name": "Wrong item"}}, {}),
    (200, {"product": {"code": CODE, "product_name": "   "}}, {}),
])
def test_unavailable_or_mismatched_results_never_make_an_offer(monkeypatch, status, body, headers):
    calls = mock_upstream(monkeypatch, [(status, body, headers)])
    assert directory.lookup_barcode(CODE) is None
    assert len(calls) == 1


def test_invalid_code_is_not_sent_upstream(monkeypatch):
    calls = mock_upstream(monkeypatch, [])
    assert directory.lookup_barcode("code12345678") is None
    assert calls == []
