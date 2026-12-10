from __future__ import annotations

import asyncio
import os
import threading
from collections import OrderedDict

from fastapi import APIRouter, HTTPException, Query
from google.api_core.exceptions import FailedPrecondition
from google.cloud.firestore_v1.base_query import FieldFilter
from pydantic import BaseModel, Field

from core.firebase import db
from core.market_config import normalize_market, SUPPORTED_MARKETS
from services.catalog_edge_cache import (
    catalog_cache,
    HOME_FEED_FRESH_TTL, HOME_FEED_STALE_TTL,
    PRODUCTS_FRESH_TTL, PRODUCTS_STALE_TTL,
    SEARCH_FRESH_TTL, SEARCH_STALE_TTL,
    safe_stream,
)
from services.deal_verdict_service import analyze_deal_verdict
from services.public_catalog_policy import evaluate_public_product, load_catalog_config
from services.public_product_service import (
    has_explicit_catalog_currency,
    is_usable_public_product,
    prepare_public_product,
    sanitize_public_product,
)
from services.smart_search_service import category_matches, rank_search_results
from services.catalog_snapshot import interleave_by_store, visible_products
from services import staging_public_offers


class ProductSearchRequest(BaseModel):
    query: str = Field(default="", max_length=200)
    country: str = Field(default="es", max_length=8)
    category: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=30, ge=1, le=40)
    # New optional fields (Batch 14B) — all backward-compatible
    store: str | None = Field(default=None, max_length=80)
    minPrice: float | None = Field(default=None, ge=0, le=1_000_000)
    maxPrice: float | None = Field(default=None, ge=0, le=1_000_000)
    minDiscount: int | None = Field(default=None, ge=0, le=100)
    trustedOnly: bool = False
    sort: str = Field(default="smart", max_length=32)

SEARCH_RELEVANCE_VERSION = 2
SEARCH_NORMALIZATION_CACHE_VERSION = 2
CATALOG_MARKET_CURRENCY_POLICY = "strict-es-v1"

router = APIRouter()


def _require_catalog() -> None:
    if db is None:
        raise HTTPException(status_code=503, detail="Catalog is temporarily unavailable")


def _cached_product(product_id: str) -> dict | None:
    """Find one product in the listing already in memory. Does not scan."""
    from services.listing_snapshot import memory_index, product_page

    pools = [memory_index(), product_page(db)]
    for pool in pools:
        if not pool:
            continue
        for raw in pool:
            if str(raw.get("id") or "") == product_id:
                return raw
    return None


def _stream_products(read_limit: int) -> list[dict]:
    """Visible products from the shared cached snapshot.

    read_limit is kept for callers; the snapshot covers every campaign so a
    store with high document ids is never cut off (see catalog_snapshot).
    The first page does not call this when a listing snapshot exists.
    """
    _require_catalog()
    return visible_products(db)


def _load_catalog_rows(
    read_limit: int,
    *,
    category: str,
    store: str,
    page: int,
    limit: int,
) -> list[dict]:
    """First page from the precomputed snapshot; filters stay bounded.

    A missing snapshot uses a few short id-range reads (so REVEL is included)
    and schedules a full rebuild off the request. The collection scan remains
    the fallback for tests and for a snapshot that cannot be built.
    """
    from services.listing_snapshot import (
        bounded_query,
        fast_sample,
        memory_index,
        persist_from_rows,
        product_page,
        schedule_rebuild,
        search_index,
    )

    if not category and not store:
        # The in-memory index is the whole catalog (0 reads) once warmup or a
        # rebuild has loaded it, so later pages and hasMore stay honest.
        index = memory_index()
        if index is None and page > 1:
            index = search_index(db)
        if index is not None:
            return index
        if page == 1:
            page_rows = product_page(db)
            if page_rows is not None:
                return page_rows
            sample = fast_sample(db)
            if sample is not None:
                schedule_rebuild(db)
                return sample
        rows = _stream_products(read_limit)
        persist_from_rows(db, rows)
        return rows

    index = search_index(db)
    if index is not None:
        return index
    cap = min(max(limit * 4, 40), 80)
    bounded = bounded_query(db, store=store, category=category, cap=cap)
    if bounded:
        return bounded
    # A category query that succeeds with nothing is the answer. An empty
    # store equality still falls through so a substring store filter can
    # use the full snapshot when the index is not built yet.
    if bounded is not None and category and not store:
        return bounded
    return _stream_products(read_limit)


def _prepare_market_product(raw: dict, market: str) -> dict | None:
    # Validate raw currency before normalization can supply a default. Use
    # the same rule for search, listing and direct detail/deal-verdict URLs.
    if market == "es" and not has_explicit_catalog_currency(raw, "EUR"):
        return None
    item = prepare_public_product(raw, market)
    if not is_usable_public_product(item, market):
        return None
    if market == "es":
        item["currency"] = "EUR"
    return item


async def _load_public_product(product_id: str, market: str) -> dict | None:
    """Load one product through the same public preparation as Product Details."""
    config = await asyncio.to_thread(load_catalog_config)

    def _prepare(raw: dict) -> dict | None:
        item = _prepare_market_product(raw, market)
        if item is None:
            return None
        if not evaluate_public_product(item, config).get("visible", False):
            return None
        return sanitize_public_product(item)

    if db is None:
        rows = await asyncio.to_thread(staging_public_offers.rows_for_market, market)
        if rows is None:
            _require_catalog()
        raw = next((row for row in rows if row.get("id") == product_id), None)
        return _prepare(raw) if raw is not None else None

    try:
        doc = await asyncio.to_thread(
            db.collection("products").document(product_id).get
        )
        if doc.exists:
            raw = {"id": doc.id, **(doc.to_dict() or {})}
            return _prepare(raw)
    except Exception:
        pass

    cached = await asyncio.to_thread(_cached_product, product_id)
    if cached is None:
        return None
    return _prepare(cached)


def _build_products_response(
    raw_docs: list[dict],
    config: dict,
    market: str,
    limit: int,
    page: int,
    category: str,
    store: str,
) -> dict:
    """Process raw Firestore docs through public catalog pipeline."""
    candidates: list[dict] = []
    seen: set[str] = set()

    for raw in raw_docs:
        item = _prepare_market_product(raw, market)
        if item is None:
            continue
        item_category = str(item.get("categoryGroup") or item.get("category") or "").lower()
        if category and category not in item_category and not category_matches(category, item_category):
            continue
        if store and store not in str(item.get("store") or item.get("source") or "").lower():
            continue
        fp = (
            item.get("fingerprint")
            or f"{item.get('store')}|{item.get('name')}|{item.get('newPrice')}"
        )
        if fp in seen:
            continue
        seen.add(fp)

        decision = evaluate_public_product(item, config)
        if not decision["visible"]:
            continue
        item["publicRankScore"] = decision["rankScore"]
        candidates.append(item)

    if config.get("smartRankingEnabled", True):
        candidates.sort(key=lambda x: x.get("publicRankScore", 50), reverse=True)
    if not store:
        # One store must not flood a page (DHgate filled every slot).
        candidates = interleave_by_store(candidates)

    offset = (page - 1) * limit
    paginated = candidates[offset: offset + limit]

    return {
        "country": market,
        "currency": SUPPORTED_MARKETS[market]["currency"],
        "page": page,
        "limit": limit,
        "count": len(paginated),
        "hasMore": len(candidates) > offset + limit,
        "products": paginated,
    }


@router.get("/products")
async def get_products(
    country: str = "es",
    limit: int = Query(50, ge=1, le=500),
    page: int = Query(1, ge=1, le=200),
    category: str | None = None,
    store: str | None = None,
):
    market = normalize_market(country)
    limit = min(limit, 40)  # read governor: cap display limit
    scan_cap = min(max(int(os.getenv("CATALOG_SCAN_LIMIT", "2000") or 2000), 300), 5000)
    read_limit = min(max(limit * 6, 120), scan_cap)
    wanted_category = (category or "").strip().lower()
    wanted_store = (store or "").strip().lower()

    key = catalog_cache.build_key(
        "products",
        market_currency_policy=CATALOG_MARKET_CURRENCY_POLICY,
        country=market,
        page=page,
        limit=limit,
        category=wanted_category or None,
        store=wanted_store or None,
    )

    async def _load() -> dict:
        if db is None and staging_public_offers.enabled():
            raw_docs = await asyncio.to_thread(staging_public_offers.rows_for_market, market)
            if raw_docs is None:
                _require_catalog()
            config = await asyncio.to_thread(load_catalog_config)
            return _build_products_response(
                raw_docs, config, market, limit, page, wanted_category, wanted_store
            )
        config, raw_docs = await asyncio.gather(
            asyncio.to_thread(load_catalog_config),
            asyncio.to_thread(
                _load_catalog_rows,
                read_limit,
                category=wanted_category,
                store=wanted_store,
                page=page,
                limit=limit,
            ),
        )
        return _build_products_response(
            raw_docs, config, market, limit, page, wanted_category, wanted_store
        )

    return await catalog_cache.get_or_load(
        key, _load, fresh_ttl=PRODUCTS_FRESH_TTL, stale_ttl=PRODUCTS_STALE_TTL
    )


@router.get("/product-detail/{product_id}")
async def get_product_detail(product_id: str, country: str = "es"):
    market = normalize_market(country)
    item = await _load_public_product(product_id, market)
    if item is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return {
        "ok": True,
        "country": market,
        "currency": SUPPORTED_MARKETS[market]["currency"],
        "product": item,
        "sections": {},
        "aiVerdict": item.get("aiVerdict") or item.get("verdict") or None,
        "dealDNA": {},
    }


@router.get("/api/products/{product_id}/deal-verdict")
async def get_product_deal_verdict(product_id: str, country: str = "es"):
    market = normalize_market(country)
    item = await _load_public_product(product_id, market)
    if item is None:
        # Hidden and missing products intentionally share the same response.
        raise HTTPException(status_code=404, detail="Product not found")
    return _honest_deal_verdict(analyze_deal_verdict(item, market=market), item)


_UNSOURCED_POSITIVE_CODES = {"trusted_product", "high_quality", "good_price_confidence"}


def _honest_deal_verdict(result: dict, item: dict) -> dict:
    """No verdict without sourced data; no positive trust claims from catalog scores."""
    from core.locale_context import get_locale
    from services.ai_verdict_policy import NO_DATA_NOTE, has_sourced_price_data, pick_language

    if has_sourced_price_data(item):
        return result
    language = pick_language(getattr(get_locale(), "language", "es"))
    result = dict(result)
    result["verdict"] = None
    result["label"] = None
    result["verdictNote"] = NO_DATA_NOTE[language]
    result["reasons"] = [
        reason for reason in result.get("reasons") or []
        if not (isinstance(reason, dict) and (
            reason.get("code") in _UNSOURCED_POSITIVE_CODES or reason.get("type") == "positive"
        ))
    ]
    return result


# Query result caching cannot help the first search for a different term.
# Reuse eligibility and normalization for the current snapshot and policy.
_SEARCH_POOL_LOCK = threading.Lock()
_SEARCH_POOLS: OrderedDict[tuple, list[dict]] = OrderedDict()
_SEARCH_POOL_COUNT = 3


def _prepare_search_candidates(raw_docs: list[dict], market: str, config: dict) -> list[dict]:
    candidates: list[dict] = []
    seen_fp: set[str] = set()
    for raw in raw_docs:
        item = _prepare_market_product(raw, market)
        if item is None:
            continue
        fp = item.get("fingerprint") or f"{item.get('store')}|{item.get('name')}|{item.get('newPrice')}"
        if fp in seen_fp:
            continue
        decision = evaluate_public_product(item, config)
        if not decision["visible"]:
            continue
        seen_fp.add(fp)
        item["publicRankScore"] = decision["rankScore"]
        candidates.append(sanitize_public_product(item))
    return candidates


def _search_candidates(market: str, config: dict) -> list[dict]:
    if db is None and staging_public_offers.enabled():
        rows = staging_public_offers.rows_for_market(market)
        if rows is None:
            _require_catalog()
        return _prepare_search_candidates(rows, market, config)

    from services.listing_snapshot import (
        fast_sample, persist_from_rows, schedule_rebuild, search_index, search_index_revision,
    )

    revision = search_index_revision()
    policy = tuple(sorted((name, repr(value)) for name, value in config.items()))

    # All callers run on a worker thread. Serialize only pool construction
    # so simultaneous novel queries do not normalize the catalog repeatedly.
    with _SEARCH_POOL_LOCK:
        key = (revision, market, policy)
        if revision is not None and revision == search_index_revision() and key in _SEARCH_POOLS:
            _SEARCH_POOLS.move_to_end(key)
            return _SEARCH_POOLS[key]
        rows = search_index(db)
        loaded_revision = search_index_revision()
        if rows is None:
            rows = fast_sample(db)
            if rows is not None:
                schedule_rebuild(db)
            else:
                rows = _stream_products(0)
                persist_from_rows(db, rows)
            # A bounded sample may be replaced during warmup; never cache it here.
            loaded_revision = None
        candidates = _prepare_search_candidates(rows, market, config)
        if revision is not None and revision == loaded_revision == search_index_revision():
            _SEARCH_POOLS[key] = candidates
            _SEARCH_POOLS.move_to_end(key)
            while len(_SEARCH_POOLS) > _SEARCH_POOL_COUNT:
                _SEARCH_POOLS.popitem(last=False)
        return candidates


@router.post("/api/products/search")
async def search_products(payload: ProductSearchRequest):
    market = normalize_market(payload.country)
    q = payload.query.strip()
    wanted_category = (payload.category or "").strip().lower()
    wanted_store = (payload.store or "").strip().lower()
    limit = max(1, min(payload.limit, 40))  # read governor: cap display limit
    sort_mode = payload.sort if payload.sort in (
        "smart", "discount_desc", "price_asc", "price_desc", "newest", "trusted"
    ) else "smart"

    key = catalog_cache.build_key(
        "search",
        relevance_version=SEARCH_RELEVANCE_VERSION,
        normalization_version=SEARCH_NORMALIZATION_CACHE_VERSION,
        country=market,
        q=q.lower() or None,
        category=wanted_category or None,
        store=wanted_store or None,
        min_price=payload.minPrice,
        max_price=payload.maxPrice,
        min_discount=payload.minDiscount,
        trusted_only=payload.trustedOnly or None,
        sort=sort_mode if sort_mode != "smart" else None,
        limit=limit,
    )

    async def _load() -> dict:
        config = await asyncio.to_thread(load_catalog_config)
        candidates = await asyncio.to_thread(_search_candidates, market, config)
        # Work on an isolated copy per hit inside the ranking function.
        # Do not let a broad query block unrelated HTTP requests on the loop.
        smart = await asyncio.to_thread(
            rank_search_results,
            candidates,
            query=q,
            category=wanted_category,
            store=wanted_store,
            min_price=payload.minPrice,
            max_price=payload.maxPrice,
            min_discount=payload.minDiscount,
            trusted_only=payload.trustedOnly,
            sort_mode=sort_mode,
            limit=limit,
        )

        return {
            "country": market,
            "currency": SUPPORTED_MARKETS[market]["currency"],
            "count": len(smart["ranked_products"]),
            "relevanceVersion": SEARCH_RELEVANCE_VERSION,
            "products": smart["ranked_products"],
            # New enrichment fields (non-breaking for old Flutter clients)
            "suggestions": smart["suggestions"],
            "detectedIntent": smart["detectedIntent"],
            "filters": smart["filters"],
        }

    return await catalog_cache.get_or_load(
        key, _load, fresh_ttl=SEARCH_FRESH_TTL, stale_ttl=SEARCH_STALE_TTL
    )
