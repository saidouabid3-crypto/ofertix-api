"""Rewrite stored product categories from the merchant's own fields.

Updates category, categoryGroup, categoryConfidence, and categoryReason.
Does not delete documents and does not change visibility.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from core.elite_categories import classify_elite_category

BATCH_LIMIT = 400


def recategorize_fields(data: dict[str, Any], *, now: str | None = None) -> dict[str, Any] | None:
    category, confidence, reason = classify_elite_category(data)
    current = str(data.get("category") or "")
    group = str(data.get("categoryGroup") or "")
    if current == category and group == category:
        return None
    return {
        "category": category,
        "categoryGroup": category,
        "categoryConfidence": confidence,
        "categoryReason": reason,
        "recategorizedAt": now or datetime.now(timezone.utc).isoformat(),
    }


def apply_recategorize(
    docs: Iterable[Any],
    *,
    apply: bool,
    batch_factory: Any | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "scanned": 0,
        "unchanged": 0,
        "wouldUpdate": 0,
        "updated": 0,
        "examples": [],
    }
    batch = batch_factory() if apply and batch_factory is not None else None
    pending = 0

    for doc in docs:
        data = doc.to_dict() or {}
        report["scanned"] += 1
        update = recategorize_fields(data, now=now)
        if update is None:
            report["unchanged"] += 1
            continue
        report["wouldUpdate"] += 1
        if len(report["examples"]) < 12:
            report["examples"].append(
                {
                    "id": getattr(doc, "id", "") or data.get("id"),
                    "from": data.get("category"),
                    "to": update["category"],
                    "reason": update["categoryReason"],
                }
            )
        if not apply:
            continue
        if batch is None:
            raise RuntimeError("batch_factory is required when apply=True")
        batch.update(doc.reference, update)
        pending += 1
        report["updated"] += 1
        if pending >= BATCH_LIMIT:
            batch.commit()
            batch = batch_factory()
            pending = 0

    if apply and batch is not None and pending:
        batch.commit()
    return report


def paged_product_docs(client: Any, *, limit: int, start_after: str | None = None, page_size: int = 200):
    """Yield at most `limit` product docs, ordered by id, in bounded pages.

    The caller gets `state["last_id"]` to resume from on the next call, so a
    run never reads the whole collection at once.
    """
    state: dict[str, Any] = {"last_id": None, "exhausted": False, "read": 0}

    def _gen():
        cursor_id = start_after
        while state["read"] < limit:
            size = min(page_size, limit - state["read"])
            query = client.collection("products").order_by("__name__")
            if cursor_id:
                # start_after accepts a snapshot or field values. A bare
                # DocumentReference raises "has no len()".
                name = client.collection("products").document(cursor_id)
                query = query.start_after({"__name__": name})
            docs = list(query.limit(size).stream())
            if not docs:
                state["exhausted"] = True
                return
            for doc in docs:
                state["read"] += 1
                state["last_id"] = doc.id
                yield doc
            cursor_id = docs[-1].id
            if len(docs) < size:
                state["exhausted"] = True
                return

    return _gen(), state
