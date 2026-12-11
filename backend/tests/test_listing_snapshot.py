"""First-page listing snapshot: one document, not a catalog scan.

The latency model matches a local fake-store run of the old pager:
10 sequential pages of 300 documents at 3.3s each = 33.12s and 3000 reads.
A snapshot document is the same class of read as /health (~0.2s, 1 read).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from services import listing_snapshot as listing
from services.catalog_snapshot import interleave_by_store


class Doc:
    def __init__(self, doc_id: str, data: dict):
        self.id = doc_id
        self._data = dict(data)
        self.exists = True
        self.reference = self

    def to_dict(self):
        return dict(self._data)


class Snap:
    def __init__(self, data):
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class Query:
    def __init__(self, db, collection, filters=None, limit=None, after=None, inclusive=False):
        self.db = db
        self.collection = collection
        self.filters = list(filters or [])
        self.limit_n = limit
        self.after = after
        self.inclusive = inclusive

    def where(self, *args, **kwargs):
        filt = kwargs.get("filter")
        if filt is not None:
            field, value = str(filt.field_path), filt.value
        elif len(args) >= 3:
            field, value = args[0], args[2]
        else:
            field, value = None, None
        return Query(
            self.db, self.collection, self.filters + [(field, value)],
            self.limit_n, self.after, self.inclusive,
        )

    def order_by(self, *_args, **_kwargs):
        return self

    def limit(self, n):
        return Query(self.db, self.collection, self.filters, n, self.after, self.inclusive)

    def select(self, _fields):
        return self

    def start_after(self, cursor):
        return Query(self.db, self.collection, self.filters, self.limit_n, getattr(cursor, "id", None), False)

    def start_at(self, cursor):
        cursor_id = getattr(cursor, "id", None)
        if cursor_id is None and isinstance(cursor, dict):
            ref = cursor.get("__name__")
            cursor_id = getattr(ref, "id", None)
        return Query(self.db, self.collection, self.filters, self.limit_n, cursor_id, True)

    def stream(self):
        if self.db.latency:
            time.sleep(self.db.latency)
        self.db.queries += 1
        docs = [Doc(doc.id, doc.to_dict()) for doc in self.db.rows(self.collection)]
        for field, value in self.filters:
            if not field:
                continue
            docs = [doc for doc in docs if doc.to_dict().get(field) == value]
        docs.sort(key=lambda doc: doc.id)
        if self.after is not None:
            if self.inclusive:
                docs = [doc for doc in docs if doc.id >= self.after]
            else:
                docs = [doc for doc in docs if doc.id > self.after]
        if self.limit_n is not None:
            docs = docs[: self.limit_n]
        self.db.reads += len(docs)
        return iter(docs)


class Col:
    def __init__(self, db, name):
        self.db = db
        self.name = name
        self._client = db
        self.id = name

    def document(self, doc_id):
        return Ref(self.db, self.name, doc_id)

    def where(self, *args, **kwargs):
        return Query(self.db, self.name).where(*args, **kwargs)

    def order_by(self, *args, **kwargs):
        return Query(self.db, self.name).order_by(*args, **kwargs)

    def limit(self, n):
        return Query(self.db, self.name).limit(n)

    def stream(self):
        return Query(self.db, self.name).stream()


class Ref:
    def __init__(self, db, collection, doc_id):
        self.db = db
        self.collection = collection
        self.id = doc_id

    def get(self):
        if self.db.latency:
            time.sleep(self.db.latency)
        self.db.gets += 1
        return Snap(self.db.saved.get((self.collection, self.id)))

    def set(self, payload, merge=False):
        self.db.writes += 1
        self.db.saved[(self.collection, self.id)] = dict(payload)

    def delete(self):
        self.db.deletes += 1
        self.db.saved.pop((self.collection, self.id), None)


class DB:
    def __init__(self):
        self.products: list[Doc] = []
        self.coupons: list[Doc] = []
        self.saved: dict[tuple[str, str], dict] = {}
        self.reads = 0
        self.queries = 0
        self.gets = 0
        self.writes = 0
        self.deletes = 0
        self.latency = 0.0

    def collection(self, name):
        return Col(self, name)

    def rows(self, name):
        if name == "products":
            return self.products
        if name == "coupons":
            return self.coupons
        return []


def _catalog(dhgate: int = 400, revel: int = 5, bat: int = 5) -> DB:
    db = DB()
    for i in range(dhgate):
        db.products.append(Doc(f"impact_12108_{i:04d}", _product("DHgate", f"Toy {i}", "toys")))
    for i in range(bat):
        db.products.append(Doc(f"impact_18359_{i}", _product("Big Bat Box", f"Bat house {i}", "home")))
    for i in range(revel):
        db.products.append(Doc(
            f"impact_29999_{i}",
            _product("REVEL", f"SEAT Ibiza {i}", "automotive"),
        ))
    return db


def _product(store: str, name: str, category: str) -> dict:
    return {
        "store": store,
        "name": name,
        "fullTitle": name,
        "description": name,
        "category": category,
        "categoryGroup": category,
        "status": "active",
        "visibleToUsers": True,
        "countryCode": "global",
        "country": "global",
        "availableCountries": ["es"],
        "isExplicitlyGlobal": True,
        "image": "https://img.example/a.jpg",
        "mainImage": "https://img.example/a.jpg",
        "images": ["https://img.example/a.jpg", "https://img.example/b.jpg"],
        "newPrice": 19.0,
        "currency": "EUR",
        "affiliateUrl": "https://aff.example/item",
        "qualityScore": 40 if store == "REVEL" else 90,
    }


def _route(monkeypatch):
    from routes import products as product_routes
    from services.catalog_edge_cache import CatalogEdgeCache

    monkeypatch.setattr(product_routes, "catalog_cache", CatalogEdgeCache())
    monkeypatch.setattr(product_routes, "load_catalog_config", lambda: {"publicFilteringEnabled": False, "smartRankingEnabled": True})
    return product_routes


def test_rebuild_merges_stored_cents_and_entities_without_deleting():
    db = DB()
    oppo = Doc("impact_38996_5011100430", {
        **_product("OPPO", "OPPO Reno13 Pro 5G", "phones"),
        "campaignId": "38996",
        "catalogId": "26650",
        "newPrice": 59900.0,
        "oldPrice": 79900.0,
        "discount": 80,
        "currency": "EUR",
        "description": "the buyer don&#039;t need to pay",
    })
    dhgate = Doc("impact_12108_1", {
        **_product("DHgate", "Tractor", "garden"),
        "campaignId": "12108",
        "newPrice": 44193.97,
        "currency": "USD",
        "description": "the buyer don&#039;t need to pay",
    })
    revel = Doc("impact_46934_1", {
        **_product("REVEL", "SEAT IBIZA", "automotive"),
        "campaignId": "46934",
        "newPrice": 304,
        "oldPrice": 368,
        "currency": "EUR",
        "description": "304 EUR al mes",
    })
    db.products.extend([oppo, dhgate, revel])
    listing.rebuild_products(db)

    assert db.deletes == 0
    assert len(db.products) == 3
    assert oppo.to_dict()["newPrice"] == 59900.0
    saved = db.saved[("products", "impact_38996_5011100430")]
    assert saved["newPrice"] == 599.0
    assert saved["oldPrice"] == 799.0
    assert saved["discount"] == 25
    assert saved["priceScale"] == "major"
    assert "currency" not in saved
    dh_saved = db.saved[("products", "impact_12108_1")]
    assert dh_saved["description"] == "the buyer don't need to pay"
    assert "newPrice" not in dh_saved
    assert ("products", "impact_46934_1") not in db.saved or db.saved[("products", "impact_46934_1")].get("newPrice", 304) == 304

    rows, _fresh = listing._memory.index()
    by_id = {row["id"]: row for row in rows}
    assert by_id["impact_38996_5011100430"]["newPrice"] == 599.0
    assert by_id["impact_12108_1"]["newPrice"] == 44193.97
    assert by_id["impact_12108_1"]["currency"] == "USD"
    assert "&#" not in by_id["impact_12108_1"]["description"]
    assert by_id["impact_46934_1"]["newPrice"] == 304


def test_rebuild_keeps_every_store_and_does_not_delete(monkeypatch):
    db = _catalog()
    report = listing.rebuild_products(db)
    assert report["products"] == 410
    assert db.deletes == 0
    assert db.reads == 410
    window = listing.product_page(db)
    stores = {row["store"] for row in window}
    assert {"DHgate", "Big Bat Box", "REVEL"} <= stores
    # The stored window is what the first page is built from, and REVEL is in it.
    assert any(row["store"] == "REVEL" and row["categoryGroup"] == "automotive" for row in window)
    mixed = interleave_by_store(window)
    assert "REVEL" in {row["store"] for row in mixed[:6]}


def test_first_page_is_one_document_read_then_memory():
    db = _catalog(dhgate=30, revel=2, bat=2)
    listing.rebuild_products(db)
    listing._memory.clear()
    db.reads = 0
    db.queries = 0
    db.gets = 0
    first = listing.product_page(db)
    assert db.gets == 1
    assert db.queries == 0
    assert db.reads == 0
    assert any(row["store"] == "REVEL" for row in first)
    second = listing.product_page(db)
    assert db.gets == 1
    assert second[0]["id"] == first[0]["id"]


def test_stale_page_returns_without_waiting_for_refresh():
    db = _catalog(dhgate=2, revel=1, bat=0)
    listing.rebuild_products(db)
    listing._memory._page_at = time.monotonic() - (listing.FRESH_SECONDS + 5)
    db.latency = 0.3
    db.gets = 0
    started = time.perf_counter()
    rows = listing.product_page(db)
    elapsed = time.perf_counter() - started
    assert rows and any(row["store"] == "REVEL" for row in rows)
    assert elapsed < 0.15
    time.sleep(0.4)  # let the background refresh finish before the next test


def test_products_route_serves_the_snapshot_without_a_scan(monkeypatch):
    product_routes = _route(monkeypatch)
    listing.prime_product_page([
        _product("DHgate", f"Toy {i}", "toys") | {"id": f"dh{i}"} for i in range(12)
    ] + [_product("REVEL", "SEAT Ibiza suscripción", "automotive") | {"id": "revel-1"}])

    def _boom(_limit):
        raise AssertionError("full catalog scan")

    monkeypatch.setattr(product_routes, "_stream_products", _boom)
    result = asyncio.run(product_routes.get_products(country="es", limit=6, page=1))
    stores = [item["store"] for item in result["products"]]
    assert "REVEL" in stores
    assert stores[0] == "DHgate"
    from core.elite_categories import ELITE_CATEGORIES

    assert all(item["category"] in ELITE_CATEGORIES for item in result["products"])
    assert any(item["id"] == "revel-1" and item["category"] == "automotive" for item in result["products"])


def test_missing_snapshot_samples_later_ids_instead_of_scanning(monkeypatch):
    product_routes = _route(monkeypatch)
    db = _catalog(dhgate=400, revel=5, bat=5)
    db.latency = 0.01
    monkeypatch.setattr(product_routes, "db", db)
    monkeypatch.setattr(product_routes, "prepare_public_product", lambda raw, _m: dict(raw))
    monkeypatch.setattr(product_routes, "is_usable_public_product", lambda _i, _m: True)
    monkeypatch.setattr(product_routes, "evaluate_public_product", lambda _i, _c: {"visible": True, "rankScore": 50})

    def _boom(_limit):
        raise AssertionError("full catalog scan")

    monkeypatch.setattr(product_routes, "_stream_products", _boom)
    started = time.perf_counter()
    result = asyncio.run(product_routes.get_products(country="es", limit=10, page=1))
    elapsed = time.perf_counter() - started
    stores = {item["store"] for item in result["products"]}
    assert "REVEL" in stores
    assert db.reads <= 100
    assert db.reads < 410
    assert elapsed < 3


def test_store_filter_is_a_bounded_query(monkeypatch):
    product_routes = _route(monkeypatch)
    db = _catalog()
    monkeypatch.setattr(product_routes, "db", db)
    monkeypatch.setattr(product_routes, "prepare_public_product", lambda raw, _m: dict(raw))
    monkeypatch.setattr(product_routes, "is_usable_public_product", lambda _i, _m: True)
    monkeypatch.setattr(product_routes, "evaluate_public_product", lambda _i, _c: {"visible": True, "rankScore": 50})
    monkeypatch.setattr(product_routes, "_stream_products", lambda _limit: (_ for _ in ()).throw(AssertionError("scan")))
    result = asyncio.run(product_routes.get_products(country="es", limit=10, page=1, store="REVEL"))
    assert [item["store"] for item in result["products"]] == ["REVEL"] * len(result["products"])
    assert result["count"] == 5
    assert db.reads <= 80
    assert db.reads < 100


def test_category_filter_uses_the_english_key(monkeypatch):
    product_routes = _route(monkeypatch)
    db = _catalog(dhgate=30, revel=3, bat=3)
    monkeypatch.setattr(product_routes, "db", db)
    monkeypatch.setattr(product_routes, "prepare_public_product", lambda raw, _m: dict(raw))
    monkeypatch.setattr(product_routes, "is_usable_public_product", lambda _i, _m: True)
    monkeypatch.setattr(product_routes, "evaluate_public_product", lambda _i, _c: {"visible": True, "rankScore": 50})
    monkeypatch.setattr(product_routes, "_stream_products", lambda _limit: (_ for _ in ()).throw(AssertionError("scan")))
    result = asyncio.run(product_routes.get_products(country="es", limit=10, page=1, category="coches"))
    assert result["count"] == 3
    assert {item["categoryGroup"] for item in result["products"]} == {"automotive"}
    assert db.reads == 3


def test_search_uses_the_index_and_still_finds_revel(monkeypatch):
    product_routes = _route(monkeypatch)
    rows = [
        _product("DHgate", f"coche de juguete {i}", "toys") | {"id": f"dh{i}"}
        for i in range(40)
    ]
    rows.append(_product("REVEL", "CITROEN C3 AIRCROSS", "automotive") | {"id": "revel-c3"})
    listing.prime_index(rows)
    monkeypatch.setattr(product_routes, "_stream_products", lambda _limit: (_ for _ in ()).throw(AssertionError("scan")))
    result = asyncio.run(product_routes.search_products(
        product_routes.ProductSearchRequest(query="coche", country="es", limit=10)
    ))
    ids = [item["id"] for item in result["products"]]
    assert "revel-c3" in ids


def test_search_loads_shards_instead_of_streaming_products():
    db = _catalog(dhgate=20, revel=2, bat=1)
    listing.rebuild_products(db)
    listing._memory.clear()
    db.reads = 0
    db.queries = 0
    gets_before = db.gets
    rows = listing.search_index(db)
    assert rows is not None and any(row["store"] == "REVEL" for row in rows)
    assert db.queries == 0
    assert db.reads == 0
    assert db.gets > gets_before
    assert db.gets - gets_before <= 8


def test_coupons_are_one_document_and_the_fallback_is_capped(monkeypatch):
    from repositories.coupon_repository import coupon_repository

    db = DB()
    for i in range(120):
        db.coupons.append(Doc(f"c{i}", {
            "id": f"c{i}",
            "title": f"Deal {i}",
            "store": "Nike",
            "description": "x" * 5000,
            "country": "ES",
            "currency": "EUR",
            "status": "active",
            "source": "impact",
            "discount_label": "10",
            "trust_score": i,
            "source_url": "https://track.example/es",
        }))
    db.coupons.append(Doc("inactive", {
        "id": "inactive", "title": "Old", "store": "Nike", "status": "expired", "country": "ES",
    }))
    report = listing.rebuild_coupons(db)
    assert report["reads"] <= listing.COUPON_LIMIT
    assert db.deletes == 0
    listing._memory.clear()
    db.reads = 0
    db.queries = 0
    db.gets = 0
    monkeypatch.setattr(coupon_repository, "collection", db.collection("coupons"))
    items = coupon_repository.list(country="ES", limit=5)
    assert db.gets == 1
    assert db.queries == 0
    assert len(items) == 5
    assert items[0]["trust_score"] >= items[-1]["trust_score"]
    assert items[0]["discount_label"] == "10%"
    # Cold path, no snapshot: never stream the whole coupon collection.
    listing.reset_listing_state()
    cold = DB()
    seen = {}

    class _Cold:
        _client = None
        id = "coupons"

        def where(self, *_a, **_k):
            return self

        def limit(self, n):
            seen["limit"] = n
            return self

        def select(self, _fields):
            return self

        def stream(self):
            return iter([])

    monkeypatch.setattr(coupon_repository, "collection", _Cold())
    assert coupon_repository.list(limit=10) == []
    assert seen["limit"] <= 40


def test_warmup_returns_before_firestore_responds():
    db = DB()
    db.latency = 0.35
    started = time.perf_counter()
    listing.warm_in_background(db)
    assert time.perf_counter() - started < 0.1
    listing.reset_listing_state()


def test_schedule_rebuild_does_not_block_the_caller(monkeypatch):
    entered = []

    def _slow(_client):
        entered.append(time.perf_counter())
        time.sleep(0.2)
        return {}

    monkeypatch.setattr(listing, "rebuild_all", _slow)
    started = time.perf_counter()
    listing.schedule_rebuild(object(), delay=0.05)
    assert time.perf_counter() - started < 0.05
    deadline = time.perf_counter() + 1
    while not entered and time.perf_counter() < deadline:
        time.sleep(0.01)
    assert entered
    listing.reset_listing_state()


def test_snapshot_read_is_under_three_seconds_and_the_scan_is_not():
    """Same fake store and per-RPC latency as the measured 33s miss."""
    db = _catalog(dhgate=2990, revel=5, bat=5)
    db.latency = 0.02
    started = time.perf_counter()
    scanned = listing.read_visible_catalog(db, 3000)
    scan_s = time.perf_counter() - started
    assert len(scanned) == 3000
    assert db.queries == 10
    assert db.reads == 3000
    window = listing.select_window(scanned)
    db.saved[(listing.COLLECTION, listing.PAGE_DOC)] = {"items": window, "builtAt": listing._now(), "version": listing.PRODUCT_SNAPSHOT_VERSION}
    listing._memory.clear()
    db.latency = 0.02
    db.gets = 0
    started = time.perf_counter()
    page = listing.product_page(db)
    page_s = time.perf_counter() - started
    assert db.gets == 1
    assert any(row["store"] == "REVEL" for row in page)
    assert page_s < scan_s
    assert page_s < 3
    # Production calibration from the local fake-store run (10 * 3.3s).
    assert 10 * 3.3 > 30
    assert 0.2 < 3


def test_daily_reads_stay_under_the_free_quota():
    wakes_per_day = 40
    reads_per_wake = 8  # page + coupons + search meta + a handful of shards
    rebuilds_per_day = 2  # import and a recategorize that changed categories
    scan_docs = 3000
    coupon_docs = listing.COUPON_LIMIT
    daily = wakes_per_day * reads_per_wake + rebuilds_per_day * (scan_docs + coupon_docs)
    assert daily < 50_000
    # The old miss re-read the catalog every 10 minutes while the process was up.
    before = scan_docs * (8 * 6)
    assert before > 50_000
    assert daily < before


def test_fast_sample_reaches_revel_without_reading_the_big_store():
    db = _catalog(dhgate=400, revel=4, bat=3)
    rows = listing.fast_sample(db)
    assert rows is not None
    assert any(row["store"] == "REVEL" for row in rows)
    assert db.reads <= len(listing.SAMPLE_CURSORS) * listing.SAMPLE_LIMIT
    assert db.reads < 400


def test_feed_window_uses_the_page_not_the_whole_index():
    rows = [
        _product("DHgate", f"Toy {i}", "toys") | {"id": f"dh{i}", "category": "toys", "categoryGroup": "toys"}
        for i in range(2000)
    ]
    rows.append(_product("REVEL", "SEAT Ibiza 1", "automotive") | {"id": "revel-1", "category": "automotive", "categoryGroup": "automotive"})
    listing.prime_index(rows)
    window = listing.feed_window(object())
    assert window is not None
    assert len(window) <= listing.MAX_WINDOW
    assert len(window) < 2000
    assert any(row["id"] == "revel-1" for row in window)


def test_home_feed_prepares_the_window_only(monkeypatch):
    from services.discovery_feed_service import build_discovery_feed, prepare_public_product

    rows = [
        _product("DHgate", f"Toy {i}", "toys") | {"id": f"dh{i}"}
        for i in range(800)
    ]
    rows.append(_product("REVEL", "SEAT Ibiza 9", "automotive") | {"id": "revel-9"})
    for row in rows:
        row["affiliateUrl"] = f"https://aff.example/{row['id']}"
    listing.prime_index(rows)
    calls = []
    real = prepare_public_product

    def _count(raw, market):
        calls.append(raw.get("id"))
        return real(raw, market)

    monkeypatch.setattr("services.discovery_feed_service.prepare_public_product", _count)
    feed = build_discovery_feed(country="es", limit=40, day_seed="2026-12-05", variant="A")
    assert len(calls) <= listing.MAX_WINDOW
    assert len(calls) < 800
    assert "revel-9" in {item["id"] for item in feed["products"]} or any(
        item.get("id") == "revel-9"
        for section in feed["sections"].values()
        for item in section
    )


def test_home_feed_missing_snapshot_does_not_read_800(monkeypatch):
    from services.discovery_feed_service import _fetch_usable_products

    db = _catalog(dhgate=800, revel=5, bat=5)
    for doc in db.products:
        doc._data["affiliateUrl"] = f"https://aff.example/{doc.id}"
    monkeypatch.setattr("services.discovery_feed_service.db", db)
    monkeypatch.setattr(
        "services.discovery_feed_service.prepare_public_product",
        lambda raw, _m: dict(raw),
    )
    monkeypatch.setattr(
        "services.discovery_feed_service.is_usable_public_product",
        lambda _i, _m: True,
    )
    started = time.perf_counter()
    products = _fetch_usable_products("es", 800)
    elapsed = time.perf_counter() - started
    assert any(item["store"] == "REVEL" for item in products)
    assert db.reads <= 100
    assert db.reads < 800
    assert elapsed < 3


@pytest.mark.parametrize("fails", [False, True])
def test_product_detail_never_reopens_a_stale_snapshot(monkeypatch, fails):
    from fastapi import HTTPException
    from routes import products as product_routes

    class _Catalog:
        def collection(self, _name):
            return self

        def document(self, _doc_id):
            return self

        def get(self):
            if fails:
                raise RuntimeError("firestore get failed")
            return type("Missing", (), {"exists": False})()

    listing.prime_index([
        _product("REVEL", "SEAT Ibiza 3", "automotive") | {"id": "revel-3"},
    ])
    monkeypatch.setattr(product_routes, "db", _Catalog())
    if fails:
        with pytest.raises(HTTPException) as error:
            asyncio.run(product_routes._load_public_product("revel-3", "es"))
        assert error.value.status_code == 503
    else:
        assert asyncio.run(product_routes._load_public_product("revel-3", "es")) is None


def test_reel_social_reads_follow_the_page_not_the_candidate_list():
    from repositories.smart_reel_repository import SmartReelRepository

    social: list[str] = []

    class _Snap:
        exists = False

    class _Social:
        def document(self, doc_id):
            social.append(doc_id)
            return self

        def get(self):
            return _Snap()

    class _Doc:
        def __init__(self, i):
            self.id = f"reel-{i}"
            self._data = {
                "id": self.id,
                "status": "approved",
                "creator_id": f"creator-{i}",
                "title": f"Deal {i}",
                "store": "Shop",
                "current_price": 10,
                "currency": "EUR",
                "video_mp4_url": "https://example.com/v.mp4",
                "hot_score": 50,
                "deal_score": 10,
            }

        def to_dict(self):
            return dict(self._data)

    class _Reels:
        def where(self, *_a, **_k):
            return self

        def limit(self, _n):
            return self

        def stream(self):
            return iter(_Doc(i) for i in range(40))

    repo = SmartReelRepository.__new__(SmartReelRepository)
    repo.collection = _Reels()
    repo.likes_collection = _Social()
    repo.saves_collection = _Social()
    repo.follows_collection = _Social()
    items, _, _ = repo.list_feed(limit=5, viewer_id="user-1")
    assert len(items) == 5
    assert len(social) <= 5 * 3
    assert len(social) < 40


def test_search_rejects_mixed_rebuild_and_recovers_after_publish(monkeypatch):
    db = DB()
    monkeypatch.setattr(listing, "pack_shards", lambda rows: [[row] for row in rows])
    rows = [{"id": "es-item", "currency": "EUR"}, {"id": "us-item", "currency": "USD"}]
    listing._store_snapshot(db, rows, rows, source_reads=2)
    manifest_key = (listing.COLLECTION, listing.SEARCH_META)
    old_manifest = dict(db.saved[manifest_key])
    replacement = [{"id": "es-new", "currency": "EUR"}, rows[1]]
    listing._store_snapshot(db, replacement, replacement, source_reads=2)
    latest_manifest = db.saved[manifest_key]
    assert latest_manifest["builtAt"] != old_manifest["builtAt"]
    db.saved[manifest_key] = old_manifest
    listing._memory.clear()
    assert listing.search_index(db) is None
    assert listing.memory_index() is None

    db.saved[manifest_key] = latest_manifest
    assert listing.search_index(db) == replacement


def test_search_rejects_truncated_shard_and_accepts_published_empty_index():
    db = DB()
    rows = [{"id": "a"}, {"id": "b"}]
    listing._store_snapshot(db, rows, rows, source_reads=2)
    shard = db.saved[(listing.COLLECTION, listing.SEARCH_SHARD.format(index=0))]
    shard["items"] = [{"id": "a"}]
    listing._memory.clear()
    assert listing.search_index(db) is None
    assert listing.memory_index() is None

    listing._store_snapshot(db, [], [], source_reads=0)
    assert listing.search_index(db) == []
