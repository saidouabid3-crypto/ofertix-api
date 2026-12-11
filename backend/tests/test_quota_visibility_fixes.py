"""Tests for the quota, visibility, honesty and catalog fixes (box PR)."""

from __future__ import annotations

import asyncio

import pytest
from google.api_core.exceptions import ResourceExhausted

from tests.test_impact_api_importer import _Api, _item, _products, _run, _settings, _Store


# ─── A. TTL cache ─────────────────────────────────────────────────────────────

def test_ttl_cache_hits_then_serves_stale_on_quota_error():
    from services.ttl_cache import TTLCache

    cache = TTLCache()
    calls = []

    def ok():
        calls.append(1)
        return ["fresh"]

    assert cache.get_or_load("k", ok, ttl=600) == ["fresh"]
    assert cache.get_or_load("k", ok, ttl=600) == ["fresh"]
    assert len(calls) == 1  # second call came from cache

    def quota():
        raise ResourceExhausted("Quota exceeded")

    # Expired TTL + quota error -> last good value instead of an error.
    assert cache.get_or_load("k", quota, ttl=0) == ["fresh"]
    assert cache.stats["stale"] == 1


def test_ttl_cache_raises_quota_error_without_stale_value():
    from services.ttl_cache import TTLCache

    with pytest.raises(ResourceExhausted):
        TTLCache().get_or_load("empty", lambda: (_ for _ in ()).throw(ResourceExhausted("q")))


def test_ttl_is_env_configurable(monkeypatch):
    from services.ttl_cache import default_ttl

    monkeypatch.setenv("PUBLIC_CACHE_TTL_SECONDS", "300")
    assert default_ttl() == 300
    monkeypatch.setenv("PUBLIC_CACHE_TTL_SECONDS", "1")
    assert default_ttl() == 30  # clamped


# ─── Root cause: id-ordered read window hid REVEL / Big Bat Box ───────────────

class _Doc:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = True

    def to_dict(self):
        return dict(self._data)


class _CatalogQuery:
    def __init__(self, db, after=None, size=None):
        self.db, self.after, self.size = db, after, size

    def where(self, *a, **k):
        return self

    def order_by(self, *_a):
        return self

    def limit(self, n):
        return _CatalogQuery(self.db, self.after, n)

    def start_after(self, cursor):
        return _CatalogQuery(self.db, cursor.id, self.size)

    def stream(self):
        self.db.reads += 1
        docs = sorted(self.db.docs, key=lambda d: d.id)
        if self.after:
            docs = [d for d in docs if d.id > self.after]
        return iter(docs[: self.size])


class _CatalogDb:
    def __init__(self, docs):
        self.docs = docs
        self.reads = 0

    def collection(self, _name):
        return _CatalogQuery(self)


def _catalog_docs():
    docs = [_Doc(f"impact_12108_{i:04d}", {"store": "DHgate"}) for i in range(400)]
    docs += [_Doc(f"impact_18359_{i}", {"store": "Big Bat Box"}) for i in range(5)]
    docs += [_Doc(f"impact_29999_{i}", {"store": "REVEL"}) for i in range(5)]
    return docs


def test_snapshot_reads_past_the_big_store_and_is_cached():
    from services.catalog_snapshot import visible_products

    db = _CatalogDb(_catalog_docs())
    rows = visible_products(db)
    stores = {row["store"] for row in rows}
    assert {"DHgate", "Big Bat Box", "REVEL"} <= stores
    reads = db.reads
    visible_products(db)
    assert db.reads == reads  # second listing costs no Firestore reads


def test_interleave_keeps_every_store_on_the_first_page():
    from services.catalog_snapshot import interleave_by_store

    items = [{"id": i, "store": "DHgate"} for i in range(30)]
    items += [{"id": "r", "store": "REVEL"}, {"id": "b", "store": "Big Bat Box"}]
    first_page = interleave_by_store(items)[:6]
    assert {"REVEL", "Big Bat Box"} <= {item["store"] for item in first_page}
    assert first_page[0]["store"] == "DHgate"  # best-ranked item still leads


def test_products_route_lists_revel_with_store_filter(monkeypatch):
    from routes import products as product_routes

    raw = [
        {"id": f"impact_12108_{i:04d}", "store": "DHgate", "name": f"Phone {i}"} for i in range(300)
    ] + [{"id": "impact_29999_1", "store": "REVEL", "name": "SEAT Ibiza"}]
    monkeypatch.setattr(product_routes, "db", object())
    monkeypatch.setattr(product_routes, "visible_products", lambda _db: [dict(r) for r in raw])
    monkeypatch.setattr(product_routes, "prepare_public_product", lambda r, m: dict(r))
    monkeypatch.setattr(product_routes, "is_usable_public_product", lambda i, m: True)
    monkeypatch.setattr(product_routes, "evaluate_public_product", lambda i, c: {"visible": True, "rankScore": 50})
    monkeypatch.setattr(product_routes, "load_catalog_config", lambda: {})
    product_routes.catalog_cache.clear()

    result = asyncio.run(product_routes.get_products(country="es", limit=40, page=1, category=None, store="REVEL"))
    data = result.get("data", result)
    assert [p["store"] for p in data["products"]] == ["REVEL"]


# ─── Importer: per-catalog cap, no wrongful expiry, https images ──────────────

def _two_campaigns(dh_items, revel_items):
    return _Api(
        campaigns=[
            {"CampaignId": "12108", "CampaignName": "DHgate", "ShippingRegions": ["SPAIN"], "AdvertiserId": "a"},
            {"CampaignId": "29999", "CampaignName": "REVEL", "ShippingRegions": ["SPAIN"], "AdvertiserId": "b"},
        ],
        catalogs=[
            {"Id": "7163", "CampaignId": "12108", "Currency": "USD"},
            {"Id": "900", "CampaignId": "29999", "Currency": "EUR"},
        ],
        items={"7163": dh_items, "900": revel_items},
    )


def _items(prefix, n, campaign):
    return [
        _item(i, CatalogItemId=f"{prefix}-{i}", CampaignId=campaign,
              Currency="USD" if campaign == "12108" else "EUR",
              ImageUrl=f"http://img.example/{prefix}-{i}.jpg")
        for i in range(n)
    ]


def test_per_catalog_cap_keeps_every_campaign():
    api = _two_campaigns(_items("DH", 50, "12108"), _items("RV", 3, "29999"))
    store = _Store()
    result = _run(api, store, settings=_settings(max_items=1000, max_items_per_catalog=10, page_size=10))
    products = _products(store)
    assert sum(1 for k in products if k.startswith("impact_12108_")) == 10
    assert sum(1 for k in products if k.startswith("impact_29999_")) == 3
    assert result["capped"] is False
    assert result["counts"]["catalogsCapped"] == 1


def test_capped_campaign_items_are_never_expired_and_complete_ones_still_expire():
    store = _Store()
    settings = _settings(max_items=1000, max_items_per_catalog=5, page_size=5)
    _run(_two_campaigns(_items("DH", 20, "12108"), _items("RV", 2, "29999")), store, settings=settings)
    # Next runs: DHgate feed changed order (capped again), REVEL dropped one item.
    for _ in range(2):
        _run(_two_campaigns(_items("DX", 20, "12108"), _items("RV", 1, "29999")), store, settings=settings)
    products = _products(store)
    dh_first = [v for k, v in products.items() if k.startswith("impact_12108_DH")]
    assert dh_first and all(v["visibleToUsers"] is True for v in dh_first)
    gone = products["impact_29999_RV-1"]
    assert gone["status"] == "expired" and gone["visibleToUsers"] is False
    assert "impact_29999_RV-1" in products  # hidden, not deleted


def test_expiry_reads_by_id_not_collection_scan():
    from importers.impact_api import expire_missing

    store = _Store()
    store.docs[("products", "impact_1_a")] = {"source": "impact_api", "impactMissStreak": 1}
    store.docs[("import_state", "impact_campaign_1")] = {"ids": ["impact_1_a"]}

    def no_scan(*_a, **_k):
        raise AssertionError("full collection scan")

    import tests.test_impact_api_importer as fake

    original = fake._Col.order_by
    fake._Col.order_by = no_scan
    try:
        expired = expire_missing(store, run_id="r2", now="n", seen_by_campaign={"1": set()}, complete_campaigns={"1"})
    finally:
        fake._Col.order_by = original
    assert expired == 1


def test_imported_images_use_https():
    api = _two_campaigns([], _items("RV", 1, "29999"))
    store = _Store()
    _run(api, store)
    product = _products(store)["impact_29999_RV-0"]
    assert product["image"].startswith("https://")
    assert all(url.startswith("https://") for url in product["images"])


def test_served_images_use_https():
    from services.public_product_service import secure_image_fields

    item = secure_image_fields({"image": "http://a/x.jpg", "images": ["http://a/y.jpg", "https://a/z.jpg"]})
    assert item["image"] == "https://a/x.jpg"
    assert item["images"] == ["https://a/y.jpg", "https://a/z.jpg"]


# ─── Reels ────────────────────────────────────────────────────────────────────

def test_ofertix_test_reel_is_hidden_but_real_reels_stay():
    from services.reel_visibility import is_public_feed_reel

    test_reel = {"status": "approved", "title": "ofertix", "description": "ofertas empleo en Madrid", "store": "Amazon"}
    real = {"status": "approved", "title": "Auriculares Sony WH-1000XM5 -30%", "store": "Amazon"}
    assert is_public_feed_reel(test_reel) is False
    assert is_public_feed_reel(real) is True


# ─── Search relevance ────────────────────────────────────────────────────────

def _search(query, items):
    from services.smart_search_service import rank_search_results

    return rank_search_results(items, query=query, limit=10)["ranked_products"]


def test_coche_prefers_cars_over_motors_and_gloves():
    items = [
        {"id": "g", "name": "Kyncilor Cycling Gloves Fingerless", "description": "ideal para moto, bici o coche", "category": "sports", "store": "DHgate", "publicRankScore": 90},
        {"id": "m", "name": "160000 RPM Brushless Motor Electric Turbo", "category": "tools", "store": "DHgate", "publicRankScore": 90},
        {"id": "s", "name": "SEAT Ibiza suscripción", "category": "automotive", "store": "REVEL", "publicRankScore": 60},
    ]
    ranked = _search("coche", items)
    assert ranked[0]["id"] == "s"
    assert "m" not in [r["id"] for r in ranked]  # 'motor' alone is not a car
    assert _search("xyzzyqq", items) == []


def test_category_filter_accepts_aliases():
    from services.smart_search_service import apply_filters

    items = [{"id": 1, "category": "automotive"}, {"id": 2, "category": "home"}]
    assert [i["id"] for i in apply_filters(items, category="coches")] == [1]
    assert [i["id"] for i in apply_filters(items, category="casa y jardín")] == [2]


# ─── B. Health ────────────────────────────────────────────────────────────────

class _ProbeDb:
    def __init__(self, exc=None):
        self.exc, self.calls = exc, 0

    def collection(self, _n):
        return self

    def document(self, _n):
        return self

    def get(self):
        self.calls += 1
        if self.exc:
            raise self.exc
        return object()


def test_health_probe_reports_quota_and_is_cached():
    from services import firestore_health

    firestore_health.reset()
    db = _ProbeDb(ResourceExhausted("Quota exceeded"))
    first = firestore_health.firestore_status(db)
    second = firestore_health.firestore_status(db)
    assert first["status"] == "quota_exceeded" and first["ok"] is False
    assert second["cached"] is True and db.calls == 1
    firestore_health.reset()
    assert firestore_health.firestore_status(_ProbeDb())["ok"] is True
    firestore_health.reset()


def test_health_endpoint_is_degraded_on_quota(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    from services import firestore_health

    firestore_health.reset()
    monkeypatch.setattr(main, "firestore_db", _ProbeDb(ResourceExhausted("Quota exceeded")))
    body = TestClient(main.app).get("/health").json()["data"]
    assert body["status"] == "degraded"
    assert body["degraded"] is True
    assert body["firestore"]["status"] == "quota_exceeded"
    firestore_health.reset()


# ─── D. AI honesty, labels, cache ────────────────────────────────────────────

def _ai_result(lang="en"):
    return {
        "success": True, "verdict": "avoid", "score": 42, "language": lang,
        "summary": "text", "dealDNA": {"trust": "low", "discount": "suspicious", "price": "fair"},
        "reasons": ["Product trust signals look good.", "Few specs listed."],
        "priceAdvice": {"isGoodPrice": True, "estimatedFairPrice": 10, "youSave": 5},
    }


def test_ai_verdict_is_null_without_price_history():
    from services.ai_verdict_policy import apply_policy

    out = apply_policy(_ai_result("fr"), {"productId": "p1", "price": 10}, "card_verdict")
    assert out["verdict"] is None and out["score"] is None and out["verdictLabel"] is None
    assert out["verdictNote"].startswith("Pas assez")
    assert out["dealDNA"]["trust"] == "unknown"
    assert out["reasons"] == ["Few specs listed."]
    assert out["priceAdvice"]["youSave"] is None


def test_ai_verdict_gets_a_human_label_with_history():
    from services.ai_verdict_policy import apply_policy

    payload = {"product": {"id": "p1", "priceHistory": [{"p": 1}, {"p": 2}]}}
    out = apply_policy(_ai_result("ar"), payload, "card_verdict")
    assert out["verdict"] == "avoid"
    assert out["verdictLabel"] == "غير موصى به"
    out = apply_policy(dict(_ai_result("en"), verdict="watch_price"), payload, "product_analysis")
    assert out["verdictLabel"] == "Watch the price"


def test_card_verdict_is_cached_per_product(monkeypatch):
    from routes import ai_search

    calls = []

    async def fake(payload, mode, role):
        calls.append(mode)
        return _ai_result("es")

    ai_search._AI_CACHE.clear()
    monkeypatch.setattr(ai_search, "_run_pro_max_uncached", fake)
    payload = {"productId": "p1", "price": 10, "lang": "es"}
    first = asyncio.run(ai_search._run_pro_max(dict(payload), "card_verdict", "fast"))
    second = asyncio.run(ai_search._run_pro_max(dict(payload), "card_verdict", "fast"))
    assert len(calls) == 1
    assert second.get("cached") is True
    assert first["verdict"] is None
    ai_search._AI_CACHE.clear()


# ─── E. Coupon labels ────────────────────────────────────────────────────────

def test_coupon_discount_labels():
    from services.coupon_labels import impact_discount_label, normalize_discount_label

    assert impact_discount_label({"DiscountPercent": "15"}) == "15%"
    assert impact_discount_label({"DiscountAmount": "10", "DiscountCurrency": "EUR"}) == "10 EUR"
    assert impact_discount_label({"DiscountAmount": "10"}) == ""  # unknown unit: no guess
    assert normalize_discount_label("15", "impact") == "15%"
    assert normalize_discount_label("15", "community") == "15"
    assert normalize_discount_label("2x1", "impact") == "2x1"
    assert normalize_discount_label("", "impact") == ""


# ─── F. Categories ───────────────────────────────────────────────────────────

def test_one_canonical_category_key_set():
    from core.elite_categories import ELITE_CATEGORIES, classify_elite_category, normalize_category_key

    assert normalize_category_key("coches") == "automotive"
    assert normalize_category_key("Casa y jardín") == "home"
    assert normalize_category_key("regalos") == "gifts"
    bat = {"name": "Bat house", "categoryPath": "Home & Garden > Bat houses"}
    car = {"name": "SEAT Ibiza", "store": "REVEL"}
    for item in (bat, car):
        assert classify_elite_category(item)[0] in ELITE_CATEGORIES


# ─── A. Recategorize is bounded ──────────────────────────────────────────────

def test_recategorize_pages_are_bounded():
    from services.catalog_recategorize import paged_product_docs

    store = _Store()
    for i in range(7):
        store.docs[("products", f"p{i}")] = {"name": "x"}
    docs, state = paged_product_docs(store, limit=5, page_size=2)
    assert len(list(docs)) == 5
    assert state["exhausted"] is False and state["last_id"] == "p4"
    # Pages advance with a document-name value, not a bare DocumentReference.
    assert [cursor["__name__"].id for cursor in store.cursors] == ["p1", "p3"]
    next_cursor = state["last_id"]
    docs, state = paged_product_docs(store, limit=5, start_after=next_cursor, page_size=2)
    assert [d.id for d in docs] == ["p5", "p6"]
    assert state["exhausted"] is True
    assert all(isinstance(cursor, dict) and set(cursor) == {"__name__"} for cursor in store.cursors)
    assert store.cursors[2]["__name__"].id == next_cursor
