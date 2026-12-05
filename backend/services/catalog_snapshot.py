"""One shared, cached read of every visible product.

Root cause this replaces: public listings read only the first
max(limit*6, 120) visible documents ordered by document id. Impact ids look
like impact_<campaignId>_<itemId>, so once DHgate (campaign 12108) had
hundreds of items, its ids filled the whole read window and REVEL / Big Bat
Box (higher campaign ids) were never read, even with ?store=REVEL.

Now the whole visible catalog (up to CATALOG_SNAPSHOT_MAX docs) is read once
per cache TTL and every listing, search, feed and detail lookup filters that
snapshot in memory. That fixes visibility and cuts Firestore reads.

Request paths must not call this on a cold cache. GET /products and
GET /coupons read the precomputed page in services.listing_snapshot
(one document, or memory). This full read rebuilds that page and is the
fallback for search when index shards are not stored yet.
"""

from __future__ import annotations

import os
from collections import OrderedDict
from typing import Any, Iterable

from services.ttl_cache import cached, public_cache

PAGE_SIZE = 300


def snapshot_max() -> int:
    try:
        value = int(os.getenv("CATALOG_SNAPSHOT_MAX", "3000") or 3000)
    except (TypeError, ValueError):
        value = 3000
    return max(200, min(10000, value))


def _read_all(client: Any, max_docs: int) -> list[dict[str, Any]]:
    from google.api_core.exceptions import FailedPrecondition
    from google.cloud.firestore_v1.base_query import FieldFilter

    collected: list[Any] = []
    cursor = None
    try:
        while len(collected) < max_docs:
            size = min(PAGE_SIZE, max_docs - len(collected))
            query = (
                client.collection("products")
                .where(filter=FieldFilter("visibleToUsers", "==", True))
                .order_by("__name__")
                .limit(size)
            )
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
        collected = list(client.collection("products").limit(max_docs).stream())
    return [{"id": doc.id, **(doc.to_dict() or {})} for doc in collected[:max_docs]]


def visible_products(client: Any) -> list[dict[str, Any]]:
    """Return copies of every visible product doc (cached, stale on quota)."""
    if client is None:
        return []
    max_docs = snapshot_max()
    rows = cached(f"catalog_snapshot:{id(client)}:{max_docs}", lambda: _read_all(client, max_docs))
    return [dict(row) for row in rows]


def invalidate() -> int:
    return public_cache.invalidate("catalog_snapshot:")


def store_key(item: dict[str, Any]) -> str:
    return str(item.get("store") or item.get("normalizedStore") or item.get("source") or "").strip().lower()


def interleave_by_store(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Round-robin across stores, keeping each store's own order.

    The first store to appear goes first, so the best-ranked item still leads,
    but one store can no longer fill a whole page.
    """
    buckets: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    for item in items:
        buckets.setdefault(store_key(item), []).append(item)
    if len(buckets) <= 1:
        return [item for bucket in buckets.values() for item in bucket]
    out: list[dict[str, Any]] = []
    queues = [list(reversed(bucket)) for bucket in buckets.values()]
    while queues:
        next_round = []
        for queue in queues:
            out.append(queue.pop())
            if queue:
                next_round.append(queue)
        queues = next_round
    return out
