"""Precomputed first page for /products and /coupons.

A cache miss used to page through every visible product (300 at a time, up
to CATALOG_SNAPSHOT_MAX) before it could return limit=2. That is about ten
sequential Firestore round trips and thousands of reads, which measured
~33s and burns the 50k/day free quota.

The unfiltered first page is a single document written by the import and
recategorize jobs (and by a background rebuild when that document is
missing). Requests read that document, or the in-memory copy, and do not
scan the products collection. Search uses the same rebuild, stored as a
few shard documents, so a cold search does not scan either. Store and
category filters use a bounded query when the index is not in memory yet.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("ofertix.listing_snapshot")

COLLECTION = "catalog_snapshots"
PAGE_DOC = "products_page"
COUPON_DOC = "coupons_page"
SEARCH_META = "search_meta"
SEARCH_SHARD = "search_shard_{index}"
PRODUCT_SNAPSHOT_VERSION = 4

FRESH_SECONDS = 600
STALE_SECONDS = 86400
DOC_MAX_AGE_SECONDS = 86400
PER_STORE = 24
MAX_WINDOW = 480
MAX_SHARD_BYTES = 700_000
MAX_DOC_BYTES = 900_000
SAMPLE_LIMIT = 20
# Document-id cursors. Impact ids are impact_<campaign>_<item>, so the
# first page is DHgate (12108) and later cursors reach REVEL (29999).
SAMPLE_CURSORS = ("", "impact_18", "impact_2", "impact_3", "p")
BOUNDED_CAP = 80
COUPON_LIMIT = 80
COUPON_FALLBACK_CAP = 40
REBUILD_DELAY_SECONDS = 3.0

PRODUCT_FIELDS = (
    "name", "title", "fullTitle", "description",
    "image", "mainImage", "imageUrl", "images",
    "newPrice", "oldPrice", "price", "discount", "currency", "currencyCode",
    "currency_code", "catalogCurrency", "catalog_currency", "normalizedCurrency",
    "priceCurrency", "merchantDefaultCurrency", "priceCurrencySource",
    "store", "source", "normalizedStore",
    "category", "categoryGroup", "categoryName", "categoryPath", "normalizedCategory",
    "categoryConfidence", "categoryReason",
    "status", "visibleToUsers", "isExpired", "active", "isActive", "publicVisible",
    "stockAvailability", "countryCode", "country_code", "country", "availableCountries", "available_countries",
    "shipsTo", "ships_to", "isExplicitlyGlobal", "sellerCountryCode", "seller_country_code",
    "pickupOnly", "pickup_only",
    "affiliateUrl", "productUrl", "mobileAffiliateUrl",
    "brand", "size", "gtin", "fingerprint",
    "qualityScore", "trustStatus", "qualityFlags", "catalogRankScore",
    "sourceTrustScoreAtImport", "riskLevel", "admissionStatus",
    "priceConfidence", "duplicateAction", "duplicateStatus", "hiddenAsDuplicate",
    "isHot", "featured", "rating", "reviewCount", "dealScore", "trustScore",
    "updatedAt", "createdAt", "importedAt",
    "campaignId", "catalogId", "feedUpdatedAt", "priceAccuracy", "priceSource", "finalPriceInStore", "priceScale", "promoCode", "promoTitle",
)

COUPON_FIELDS = (
    "id", "title", "code", "store", "description", "country", "currency", "source",
    "discount_label", "expires_at", "source_url", "created_by", "status",
    "verified_works", "verified_failed", "trust_score", "hot_votes",
    "cold_votes", "hot_score", "created_at", "updated_at",
)

_stats: dict[str, int] = {
    "page_gets": 0,
    "coupon_gets": 0,
    "shard_gets": 0,
    "sample_queries": 0,
    "sample_docs": 0,
    "full_scan_docs": 0,
    "bounded_docs": 0,
    "writes": 0,
}
_stats_lock = threading.Lock()

_gen = 0
_gen_lock = threading.Lock()
_timer: threading.Timer | None = None
_timer_lock = threading.Lock()
_dirty = False
_rebuild_client: Any = None
_rebuild_lock = threading.Lock()
_warm_started = False


def read_stats() -> dict[str, int]:
    with _stats_lock:
        return dict(_stats)


def _count(key: str, amount: int = 1) -> None:
    with _stats_lock:
        _stats[key] = _stats.get(key, 0) + amount


class _Memory:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._page: list[dict[str, Any]] | None = None
        self._page_at = 0.0
        self._index: list[dict[str, Any]] | None = None
        self._index_at = 0.0
        self._coupons: list[dict[str, Any]] | None = None
        self._coupons_at = 0.0

    def clear(self) -> None:
        with self._lock:
            self._page = self._index = self._coupons = None
            self._page_at = self._index_at = self._coupons_at = 0.0

    def _view(self, rows: list[dict[str, Any]] | None, at: float) -> tuple[list[dict[str, Any]] | None, bool]:
        if rows is None:
            return None, False
        import time

        age = time.monotonic() - at
        if age >= STALE_SECONDS:
            return None, False
        return [dict(row) for row in rows], age < FRESH_SECONDS

    def page(self) -> tuple[list[dict[str, Any]] | None, bool]:
        with self._lock:
            return self._view(self._page, self._page_at)

    def index(self) -> tuple[list[dict[str, Any]] | None, bool]:
        with self._lock:
            return self._view(self._index, self._index_at)

    def coupons(self) -> tuple[list[dict[str, Any]] | None, bool]:
        with self._lock:
            return self._view(self._coupons, self._coupons_at)

    def _stamp(self) -> float:
        import time

        return time.monotonic()

    def set_page(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._page = [dict(row) for row in rows]
            self._page_at = self._stamp()

    def set_index(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._index = [dict(row) for row in rows]
            self._index_at = self._stamp()

    def set_coupons(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._coupons = [dict(row) for row in rows]
            self._coupons_at = self._stamp()


_memory = _Memory()


def reset_listing_state() -> None:
    """Drop in-process listing state. Tests call this between cases."""
    global _gen, _timer, _dirty, _rebuild_client, _warm_started
    with _gen_lock:
        _gen += 1
    with _timer_lock:
        _dirty = False
        _rebuild_client = None
        if _timer is not None:
            _timer.cancel()
            _timer = None
    _memory.clear()
    _warm_started = False
    with _refresh_lock:
        _refreshing.clear()
    with _stats_lock:
        for key in _stats:
            _stats[key] = 0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_size(payload: Any) -> int:
    return len(json.dumps(payload, default=str, ensure_ascii=False).encode("utf-8"))


def _clip(value: Any, limit: int) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if hasattr(value, "isoformat") and not isinstance(value, str):
        try:
            return value.isoformat()
        except Exception:
            return str(value)[:limit]
    text = str(value)
    return text if len(text) <= limit else text[:limit]


def _as_list(value: Any, limit: int, item_limit: int) -> list[Any]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:limit]:
        if isinstance(item, str):
            out.append(item[:item_limit])
        elif isinstance(item, (int, float, bool)):
            out.append(item)
    return out


def slim_product(raw: dict[str, Any]) -> dict[str, Any]:
    """Fields the public list, search, and category pipeline actually read."""
    item: dict[str, Any] = {}
    if raw.get("id"):
        item["id"] = str(raw["id"])[:240]
    for key in PRODUCT_FIELDS:
        if key not in raw or raw.get(key) is None:
            continue
        value = raw.get(key)
        if key in {"description"}:
            item[key] = _clip(value, 500)
        elif key in {"name", "title", "fullTitle", "store", "brand", "category", "categoryGroup", "categoryName"}:
            item[key] = _clip(value, 180)
        elif key in {"availableCountries", "available_countries", "shipsTo", "ships_to"}:
            values = value.split(",") if isinstance(value, str) else value
            item[key] = _as_list(values, 16, 50)
        elif key in {"images", "qualityFlags"}:
            item[key] = _as_list(value, 8 if key == "images" else 16, 400)
        elif isinstance(value, (str, int, float, bool)) or hasattr(value, "isoformat"):
            item[key] = _clip(value, 400)
    return item


def slim_coupon(raw: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {}
    for key in COUPON_FIELDS:
        if key not in raw or raw.get(key) is None:
            continue
        limit = 300 if key in {"description", "title"} else 700
        item[key] = _clip(raw.get(key), limit)
    if raw.get("id") and "id" not in item:
        item["id"] = str(raw["id"])[:160]
    return item


def _doc_row(doc: Any) -> dict[str, Any] | None:
    to_dict = getattr(doc, "to_dict", None)
    data = to_dict() if callable(to_dict) else None
    if not isinstance(data, dict):
        return None
    row = dict(data)
    doc_id = getattr(doc, "id", None)
    if doc_id and not row.get("id"):
        row["id"] = doc_id
    return row


def _is_mock(value: Any) -> bool:
    return type(value).__name__ in {"MagicMock", "Mock", "AsyncMock"}


def _collection(client: Any, name: str) -> Any:
    if client is None or _is_mock(client):
        raise RuntimeError("no firestore client")
    col = client.collection(name)
    if _is_mock(col) or not hasattr(col, "document") and name == COLLECTION:
        raise RuntimeError("no firestore client")
    if _is_mock(col):
        raise RuntimeError("no firestore client")
    return col


def _read_doc(client: Any, doc_id: str, stat: str) -> dict[str, Any] | None:
    try:
        snap = _collection(client, COLLECTION).document(doc_id).get()
    except Exception:
        return None
    _count(stat)
    if getattr(snap, "exists", False) is not True:
        return None
    data = snap.to_dict() if callable(getattr(snap, "to_dict", None)) else None
    return data if isinstance(data, dict) else None


def _write_doc(client: Any, doc_id: str, payload: dict[str, Any]) -> None:
    if _json_size(payload) > MAX_DOC_BYTES:
        raise ValueError(f"{doc_id} exceeds the Firestore document limit")
    _collection(client, COLLECTION).document(doc_id).set(payload)
    _count("writes")


def _items(data: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if not isinstance(data, dict):
        return None
    raw = data.get("items")
    if not isinstance(raw, list):
        return None
    return [row for row in raw if isinstance(row, dict)]


def _product_items(data: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if not data or data.get("version") != PRODUCT_SNAPSHOT_VERSION:
        return None
    return _items(data)


def _doc_expired(data: dict[str, Any] | None) -> bool:
    if not isinstance(data, dict):
        return False
    text = str(data.get("builtAt") or "")
    if not text:
        return False
    try:
        built = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    if built.tzinfo is None:
        built = built.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - built).total_seconds()
    return age > DOC_MAX_AGE_SECONDS


def _project(query: Any, fields: tuple[str, ...]) -> Any:
    select = getattr(query, "select", None)
    if not callable(select):
        return query
    try:
        return select(list(fields))
    except Exception:
        return query


_refresh_lock = threading.Lock()
_refreshing: set[str] = set()


def _refresh_later(name: str, reload) -> None:
    """Stale-while-revalidate: the caller already has rows to return."""
    with _refresh_lock:
        if name in _refreshing:
            return
        _refreshing.add(name)

    def _run() -> None:
        try:
            reload()
        except Exception:
            logger.warning("Listing refresh failed for %s", name, exc_info=True)
        finally:
            with _refresh_lock:
                _refreshing.discard(name)

    threading.Thread(target=_run, name=f"listing-refresh-{name}", daemon=True).start()


def _serve_memory(name: str, view: tuple[list[dict[str, Any]] | None, bool], reload) -> list[dict[str, Any]] | None:
    rows, fresh = view
    if rows is None:
        return None
    if not fresh:
        _refresh_later(name, reload)
    return rows


def product_page(client: Any) -> list[dict[str, Any]] | None:
    """Interleaved listing window. None when no snapshot is stored yet."""
    cached = _serve_memory("page", _memory.page(), lambda: _reload_page(client))
    if cached is not None:
        return cached
    data = _read_doc(client, PAGE_DOC, "page_gets")
    items = _product_items(data)
    if items is None:
        return None
    _memory.set_page(items)
    if _doc_expired(data):
        schedule_rebuild(client)
    return [dict(row) for row in items]


def _reload_page(client: Any) -> None:
    data = _read_doc(client, PAGE_DOC, "page_gets")
    items = _product_items(data)
    if items is not None:
        _memory.set_page(items)
        if _doc_expired(data):
            schedule_rebuild(client)


def coupon_page(client: Any) -> list[dict[str, Any]] | None:
    cached = _serve_memory("coupons", _memory.coupons(), lambda: _reload_coupons(client))
    if cached is not None:
        return cached
    data = _read_doc(client, COUPON_DOC, "coupon_gets")
    items = _items(data)
    if items is None:
        return None
    _memory.set_coupons(items)
    return [dict(row) for row in items]


def _reload_coupons(client: Any) -> None:
    data = _read_doc(client, COUPON_DOC, "coupon_gets")
    items = _items(data)
    if items is not None:
        _memory.set_coupons(items)


def search_index(client: Any) -> list[dict[str, Any]] | None:
    """Whole-catalog slim index. None when shards have not been built."""
    cached = _serve_memory("index", _memory.index(), lambda: _reload_index(client))
    if cached is not None:
        return cached
    loaded = _load_shards(client)
    if loaded is None:
        return None
    _memory.set_index(loaded)
    return [dict(row) for row in loaded]


def _reload_index(client: Any) -> None:
    loaded = _load_shards(client)
    if loaded is not None:
        _memory.set_index(loaded)


def _load_shards(client: Any) -> list[dict[str, Any]] | None:
    meta = _read_doc(client, SEARCH_META, "shard_gets")
    if meta is None or meta.get("version") != PRODUCT_SNAPSHOT_VERSION:
        return None
    generation = meta.get("builtAt")
    count = meta.get("shards")
    expected_rows = meta.get("count")
    if (
        not isinstance(generation, str)
        or not generation
        or type(count) is not int
        or not 0 <= count <= 40
        or type(expected_rows) is not int
        or expected_rows < 0
    ):
        return None
    rows: list[dict[str, Any]] = []
    for index in range(count):
        doc = _read_doc(client, SEARCH_SHARD.format(index=index), "shard_gets")
        # A writer replaces the shards before publishing the manifest.
        if doc is None or doc.get("builtAt") != generation:
            return None
        items = _product_items(doc)
        if not items:
            return None
        rows.extend(items)
    return rows if len(rows) == expected_rows else None


def memory_index() -> list[dict[str, Any]] | None:
    """Whole-catalog index if this process already loaded it. No Firestore read."""
    rows, _fresh = _memory.index()
    return rows


def memory_catalog() -> list[dict[str, Any]] | None:
    """In-memory index or page. Does not touch Firestore."""
    rows = memory_index()
    if rows is not None:
        return rows
    page, _fresh = _memory.page()
    return page


def feed_window(client: Any) -> list[dict[str, Any]] | None:
    """Rows for /home-feed: the precomputed page, never the whole catalog.

    The in-memory search index can hold every visible product. Scoring that
    list on a request is what made /home-feed run past 80s. This returns the
    interleaved window (one snapshot document, or the same window cut from
    the index already in memory).
    """
    page, _fresh = _memory.page()
    if page is not None:
        return page
    index = memory_index()
    if index is not None:
        return select_window(index) if index else []
    loaded = product_page(client)
    if loaded is not None:
        return loaded
    sample = fast_sample(client)
    if sample is not None:
        schedule_rebuild(client)
        return sample if len(sample) <= MAX_WINDOW else select_window(sample)
    return None


def _cheap_score(row: dict[str, Any]) -> float:
    try:
        return float(row.get("qualityScore") or row.get("publicRankScore") or row.get("dealScore") or 0)
    except (TypeError, ValueError):
        return 0.0


def select_window(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep several of each store so the first page can interleave all of them."""
    buckets: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for row in rows:
        key = str(row.get("store") or row.get("source") or "").strip().lower()
        buckets.setdefault(key, []).append(row)
    for bucket in buckets.values():
        bucket.sort(key=_cheap_score, reverse=True)
    picked: list[dict[str, Any]] = []
    for bucket in buckets.values():
        picked.extend(bucket[:PER_STORE])
    if len(picked) <= MAX_WINDOW:
        return [slim_product(row) for row in picked]
    # One from every store, then fill from the already chosen head.
    head = [bucket[0] for bucket in buckets.values() if bucket]
    if len(head) >= MAX_WINDOW:
        return [slim_product(row) for row in head[:MAX_WINDOW]]
    seen = {id(row) for row in head}
    for row in picked:
        if len(head) >= MAX_WINDOW:
            break
        if id(row) in seen:
            continue
        head.append(row)
        seen.add(id(row))
    return [slim_product(row) for row in head]


def pack_shards(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    shards: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 64
    for item in items:
        item_size = _json_size(item) + 1
        if current and size + item_size > MAX_SHARD_BYTES:
            shards.append(current)
            current = []
            size = 64
        current.append(item)
        size += item_size
    if current:
        shards.append(current)
    return shards


def _store_snapshot(client: Any, window: list[dict[str, Any]], index_rows: list[dict[str, Any]], source_reads: int) -> None:
    built = _now()
    shards = pack_shards(index_rows)
    page = {
        "version": PRODUCT_SNAPSHOT_VERSION,
        "builtAt": built,
        "count": len(window),
        "sourceReads": source_reads,
        "items": window,
    }
    while len(page["items"]) > 1 and _json_size(page) > MAX_DOC_BYTES:
        page["items"] = page["items"][: max(1, len(page["items"]) // 2)]
        page["count"] = len(page["items"])
    _write_doc(client, PAGE_DOC, page)
    for index, shard in enumerate(shards):
        _write_doc(client, SEARCH_SHARD.format(index=index), {"version": PRODUCT_SNAPSHOT_VERSION, "builtAt": built, "items": shard})
    _write_doc(
        client,
        SEARCH_META,
        {"version": PRODUCT_SNAPSHOT_VERSION, "builtAt": built, "shards": len(shards), "count": len(index_rows)},
    )


def _invalidate_rendered_pages() -> None:
    try:
        from services.catalog_edge_cache import catalog_cache

        catalog_cache.invalidate_prefix("catalog:products:")
        catalog_cache.invalidate_prefix("catalog:search:")
        catalog_cache.invalidate_prefix("catalog:discovery_feed:")
    except Exception:
        logger.warning("Could not clear rendered catalog pages")


def read_visible_catalog(client: Any, max_docs: int) -> list[dict[str, Any]]:
    """Projected, paged read used only to rebuild the snapshot."""
    from google.api_core.exceptions import FailedPrecondition
    from google.cloud.firestore_v1.base_query import FieldFilter

    from services.catalog_snapshot import PAGE_SIZE

    collected: list[Any] = []
    cursor = None
    try:
        while len(collected) < max_docs:
            size = min(PAGE_SIZE, max_docs - len(collected))
            query = (
                _collection(client, "products")
                .where(filter=FieldFilter("visibleToUsers", "==", True))
                .order_by("__name__")
                .limit(size)
            )
            query = _project(query, PRODUCT_FIELDS)
            if cursor is not None:
                query = query.start_after(cursor)
            docs = list(query.stream())
            if not docs:
                break
            collected.extend(docs)
            cursor = docs[-1]
            if len(docs) < size:
                break
    except FailedPrecondition:
        query = _project(_collection(client, "products").limit(max_docs), PRODUCT_FIELDS)
        collected = list(query.stream())
    _count("full_scan_docs", len(collected[:max_docs]))
    rows = []
    for doc in collected[:max_docs]:
        row = _doc_row(doc)
        if row is not None:
            rows.append(row)
    return rows


def _persist_row_patches(client: Any, collection: str, patches: list[tuple[str, dict[str, Any]]]) -> None:
    """Merge corrected fields onto existing documents. Never deletes them."""
    for doc_id, patch in patches:
        if not doc_id or not patch:
            continue
        try:
            client.collection(collection).document(doc_id).set(patch, merge=True)
        except Exception:
            logger.warning("Catalog correction was not saved for %s", collection)
            return


def rebuild_products(client: Any) -> dict[str, Any]:
    from services.catalog_snapshot import snapshot_max
    from importers.impact_prices import storage_patch

    if client is None:
        return {"ok": False}
    rows = read_visible_catalog(client, snapshot_max())
    patches = []
    for row in rows:
        patch = storage_patch(row)
        if not patch:
            continue
        row.update(patch)
        doc_id = str(row.get("id") or "")
        if doc_id:
            patches.append((doc_id, patch))
    _persist_row_patches(client, "products", patches)
    window = select_window(rows)
    index_rows = [slim_product(row) for row in rows]
    _store_snapshot(client, window, index_rows, len(rows))
    _memory.set_page(window)
    _memory.set_index(index_rows)
    _invalidate_rendered_pages()
    logger.info(
        "Rebuilt product listing window=%s index=%s reads=%s",
        len(window), len(index_rows), len(rows),
    )
    return {"ok": True, "products": len(rows), "window": len(window), "shards": len(pack_shards(index_rows))}


def rebuild_coupons(client: Any) -> dict[str, Any]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    if client is None:
        return {"ok": False}
    try:
        query = (
            _collection(client, "coupons")
            .where(filter=FieldFilter("status", "==", "active"))
            .limit(COUPON_LIMIT)
        )
        query = _project(query, COUPON_FIELDS)
        docs = list(query.stream())
    except Exception:
        logger.warning("Coupon snapshot was not rebuilt", exc_info=True)
        return {"ok": False}
    _count("bounded_docs", len(docs))
    from importers.impact_prices import unescape_user_text

    items = []
    coupon_patches: list[tuple[str, dict[str, Any]]] = []
    for doc in docs:
        row = _doc_row(doc)
        if row is None or str(row.get("status") or "active") != "active":
            continue
        patch = {}
        for key in ("title", "description", "store", "discount_label"):
            decoded = unescape_user_text(row.get(key))
            if isinstance(row.get(key), str) and decoded != row.get(key):
                patch[key] = decoded
        doc_id = str(row.get("id") or "")
        if patch:
            row.update(patch)
            if doc_id:
                coupon_patches.append((doc_id, patch))
        items.append(slim_coupon(row))
    _persist_row_patches(client, "coupons", coupon_patches)
    payload = {"version": 1, "builtAt": _now(), "count": len(items), "items": items}
    _write_doc(client, COUPON_DOC, payload)
    _memory.set_coupons(items)
    logger.info("Rebuilt coupon listing count=%s reads=%s", len(items), len(docs))
    return {"ok": True, "coupons": len(items), "reads": len(docs)}


def rebuild_all(client: Any) -> dict[str, Any]:
    return {"products": rebuild_products(client), "coupons": rebuild_coupons(client)}


def persist_from_rows(client: Any, rows: list[dict[str, Any]]) -> bool:
    """Store a snapshot from a scan the caller already paid for."""
    if client is None or not rows:
        return False
    window = select_window(rows)
    index_rows = [slim_product(dict(row)) for row in rows]
    try:
        _store_snapshot(client, window, index_rows, len(rows))
    except Exception:
        logger.warning("Could not store the listing snapshot", exc_info=True)
        return False
    _memory.set_page(window)
    _memory.set_index(index_rows)
    _invalidate_rendered_pages()
    return True


def schedule_rebuild(client: Any, delay: float = REBUILD_DELAY_SECONDS) -> None:
    """Trailing-debounce a full rebuild. Returns immediately."""
    global _timer, _dirty, _rebuild_client
    if client is None:
        return
    with _gen_lock:
        gen = _gen
    with _timer_lock:
        _rebuild_client = client
        _dirty = True
        if _timer is not None:
            _timer.cancel()

        def _fire() -> None:
            with _gen_lock:
                if _gen != gen:
                    return
            _rebuild_entry()

        timer = threading.Timer(max(0.0, delay), _fire)
        timer.daemon = True
        timer.name = "catalog-snapshot-rebuild"
        _timer = timer
        timer.start()


def _rebuild_entry() -> None:
    global _dirty
    if not _rebuild_lock.acquire(blocking=False):
        return
    try:
        while True:
            with _timer_lock:
                if not _dirty:
                    return
                _dirty = False
                client = _rebuild_client
            if client is None:
                return
            try:
                rebuild_all(client)
            except Exception:
                logger.warning("Listing snapshot rebuild failed", exc_info=True)
            with _timer_lock:
                if not _dirty:
                    return
    finally:
        _rebuild_lock.release()


def fast_sample(client: Any) -> list[dict[str, Any]] | None:
    """A few short id-range reads so a missing snapshot still returns quickly.

    The first range is the low document ids (DHgate). Later ranges start at
    higher campaign ids so REVEL is in the sample. The background rebuild
    replaces this with the full interleaved window.
    """
    from google.cloud.firestore_v1.base_query import FieldFilter

    if client is None:
        return None
    try:
        col = _collection(client, "products")
    except Exception:
        return None
    if not hasattr(col, "document"):
        return None
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    queries = 0
    for cursor in SAMPLE_CURSORS:
        try:
            query = (
                col.where(filter=FieldFilter("visibleToUsers", "==", True))
                .order_by("__name__")
                .limit(SAMPLE_LIMIT)
            )
            query = _project(query, PRODUCT_FIELDS)
            if cursor:
                query = query.start_at(col.document(cursor))
            docs = list(query.stream())
        except Exception:
            continue
        queries += 1
        _count("sample_queries")
        for doc in docs:
            row = _doc_row(doc)
            if row is None:
                continue
            doc_id = str(row.get("id") or "")
            if not doc_id or doc_id in seen:
                continue
            if row.get("visibleToUsers") is False:
                continue
            seen.add(doc_id)
            rows.append(row)
            _count("sample_docs")
    if queries == 0:
        return None
    logger.info("Listing sample queries=%s docs=%s", queries, len(rows))
    return rows


def bounded_query(client: Any, *, store: str, category: str, cap: int) -> list[dict[str, Any]] | None:
    """Indexed read capped well below a catalog scan. None if it cannot run."""
    from google.api_core.exceptions import FailedPrecondition
    from google.cloud.firestore_v1.base_query import FieldFilter

    if client is None:
        return None
    cap = max(1, min(int(cap or 1), BOUNDED_CAP))
    try:
        col = _collection(client, "products")
    except Exception:
        return None
    try:
        if category:
            return _query_category(col, category, cap, store=store, failed=FailedPrecondition, field_filter=FieldFilter)
        if store:
            return _query_store(col, store, cap, field_filter=FieldFilter)
    except Exception:
        logger.warning("Bounded catalog query failed", exc_info=True)
        return None
    return None


def _query_store(col: Any, store: str, cap: int, *, field_filter: Any) -> list[dict[str, Any]] | None:
    variants: list[str] = []
    raw = store.strip()
    for candidate in (raw, raw.upper(), raw.title(), raw.lower()):
        if candidate and candidate not in variants:
            variants.append(candidate)
    ran = False
    for variant in variants[:4]:
        try:
            query = col.where(filter=field_filter("store", "==", variant)).limit(cap)
            query = _project(query, PRODUCT_FIELDS)
            docs = list(query.stream())
        except Exception:
            continue
        ran = True
        rows = []
        for doc in docs:
            row = _doc_row(doc)
            if row is not None and row.get("visibleToUsers") is not False:
                rows.append(row)
        _count("bounded_docs", len(docs))
        if rows:
            return rows
    return [] if ran else None


def _query_category(col: Any, category: str, cap: int, *, store: str, failed: type[BaseException], field_filter: Any) -> list[dict[str, Any]] | None:
    from core.elite_categories import normalize_category_key

    key = normalize_category_key(category) or category.strip().lower()
    if not key:
        return []
    attempts = (
        (("visibleToUsers", True), ("categoryGroup", key)),
        (("categoryGroup", key),),
        (("category", key),),
    )
    for fields in attempts:
        query: Any = col
        for name, value in fields:
            query = query.where(filter=field_filter(name, "==", value))
        query = _project(query.limit(cap), PRODUCT_FIELDS)
        try:
            docs = list(query.stream())
        except failed:
            continue
        except Exception:
            continue
        rows = []
        for doc in docs:
            row = _doc_row(doc)
            if row is None or row.get("visibleToUsers") is False:
                continue
            if store and store.strip().lower() not in str(row.get("store") or row.get("source") or "").lower():
                continue
            rows.append(row)
        _count("bounded_docs", len(docs))
        return rows
    return None


def warm_in_background(client: Any) -> None:
    """Load stored pages into memory. Does not block /health and does not scan."""
    global _warm_started
    if client is None:
        return
    with _gen_lock:
        if _warm_started:
            return
        _warm_started = True
        gen = _gen

    def _run() -> None:
        try:
            if _generation_is(gen):
                return
            data = _read_doc(client, PAGE_DOC, "page_gets")
            items = _product_items(data)
            if items is not None:
                _memory.set_page(items)
            coupons = _items(_read_doc(client, COUPON_DOC, "coupon_gets"))
            if coupons is not None:
                _memory.set_coupons(coupons)
            index = _load_shards(client)
            if index is not None:
                _memory.set_index(index)
                _invalidate_rendered_pages()
            if _generation_is(gen):
                return
            if items is None:
                schedule_rebuild(client)
            elif coupons is None:
                try:
                    rebuild_coupons(client)
                except Exception:
                    logger.warning("Coupon warmup rebuild failed", exc_info=True)
            if items is not None and _doc_expired(data):
                schedule_rebuild(client)
        except Exception:
            logger.warning("Catalog warmup failed", exc_info=True)

    threading.Thread(target=_run, name="catalog-warmup", daemon=True).start()


def _generation_is(gen: int) -> bool:
    with _gen_lock:
        return _gen != gen


def prime_product_page(items: list[dict[str, Any]]) -> None:
    _memory.set_page(items)


def prime_coupons(items: list[dict[str, Any]]) -> None:
    _memory.set_coupons(items)


def prime_index(items: list[dict[str, Any]]) -> None:
    _memory.set_index(items)
