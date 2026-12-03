"""Delete the Ofertix product catalog without copying it.

Deletes every document in ``products`` and ``marketplace_items``, their
subcollections, and ``price_history`` rows whose ``productId`` is one of
those documents. Nothing is written to ``catalog_backups`` or to a local
file. Cloudinary images are left in place.

Pages are 100 documents, ordered by document id. Price history is loaded
with ``productId in`` queries of at most 30 ids. Deletes commit in batches
of at most 400. A crashed run can be started again: whatever is still in
the catalog is deleted, and a fresh run is refused while one is active.

From the backend directory, with Firebase credentials in the environment:

    python scripts/purge_catalog.py --dry-run
    python scripts/purge_catalog.py --apply

HTTP, after the API is deployed:

    POST /api/jobs/purge-catalog
    header X-Job-Secret
    body {"confirm":"DELETE-ALL-PRODUCTS"}

    GET /api/jobs/purge-catalog/status
    header X-Job-Secret
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

BASE_DIR = __import__("pathlib").Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from google.cloud.firestore_v1.base_query import FieldFilter

logger = logging.getLogger("ofertix.purge")

EXPECTED_PROJECT_ID = "ofertix-435a6"
CONFIRM_PHRASE = "DELETE-ALL-PRODUCTS"
PRODUCTS = "products"
MARKETPLACE_ITEMS = "marketplace_items"
PRICE_HISTORY = "price_history"
STATUS_COLLECTION = "jobs_status"
STATUS_DOC = "catalog_purge"
PAGE_SIZE = 100
IN_LIMIT = 30
BATCH_LIMIT = 400
HEARTBEAT_STALE = timedelta(seconds=120)

_PROCESS_LOCK = threading.Lock()


class PurgeError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime | None = None) -> str:
    return (moment or _now()).isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _project_id(client: Any) -> str:
    return str(getattr(client, "project", "") or "")


def _require_project(client: Any) -> str:
    project_id = _project_id(client)
    if project_id != EXPECTED_PROJECT_ID:
        raise PurgeError(
            f"Refusing to purge Firestore project {project_id or '(unknown)'}. "
            f"Expected {EXPECTED_PROJECT_ID}.",
            status_code=409,
        )
    return project_id


def _empty_counts() -> dict[str, int]:
    return {
        "products": 0,
        "productSubcollectionDocs": 0,
        "marketplaceItems": 0,
        "marketplaceSubcollectionDocs": 0,
        "priceHistory": 0,
        "priceHistorySubcollectionDocs": 0,
    }


def _status_ref(client: Any) -> Any:
    return client.collection(STATUS_COLLECTION).document(STATUS_DOC)


def read_purge_status(client: Any) -> dict[str, Any]:
    snap = _status_ref(client).get()
    if not getattr(snap, "exists", False):
        return {"state": "idle", "cloudinary": "left_in_place"}
    data = dict(snap.to_dict() or {})
    data.setdefault("state", "idle")
    data.setdefault("cloudinary", "left_in_place")
    return data


def _write_status(client: Any, payload: dict[str, Any]) -> dict[str, Any]:
    body = dict(payload)
    body["cloudinary"] = "left_in_place"
    body["updatedAt"] = _iso()
    _status_ref(client).set(body)
    return body


def _heartbeat_fresh(payload: dict[str, Any]) -> bool:
    seen = _parse_time(payload.get("heartbeatAt") or payload.get("updatedAt"))
    if seen is None:
        return False
    return _now() - seen <= HEARTBEAT_STALE


def claim_purge(client: Any) -> dict[str, Any]:
    """Mark a run as started. Refuse when another run still looks alive."""
    project_id = _require_project(client)
    with _PROCESS_LOCK:
        current = read_purge_status(client)
        if current.get("state") == "running" and _heartbeat_fresh(current):
            raise PurgeError("A catalog purge is already running.", status_code=409)
        now = _iso()
        payload = {
            "state": "running",
            "startedAt": now,
            "updatedAt": now,
            "heartbeatAt": now,
            "page": 0,
            "phase": "starting",
            "error": None,
            "projectId": project_id,
            **_empty_counts(),
        }
        return _write_status(client, payload)


def _touch(client: Any, status: dict[str, Any], **changes: Any) -> None:
    status.update(changes)
    status["heartbeatAt"] = _iso()
    status["state"] = "running"
    status["error"] = None
    _write_status(client, status)


def _mark_finished(client: Any, status: dict[str, Any], *, error: str | None) -> dict[str, Any]:
    status["state"] = "error" if error else "done"
    status["error"] = error
    status["phase"] = "done" if not error else status.get("phase") or "error"
    status["heartbeatAt"] = _iso()
    return _write_status(client, status)


class _Batcher:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.batch = client.batch()
        self.pending = 0

    def delete(self, ref: Any) -> None:
        self.batch.delete(ref)
        self.pending += 1
        if self.pending >= BATCH_LIMIT:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            self.batch.commit()
            self.batch = self.client.batch()
            self.pending = 0


def _first_page(collection: Any, page_size: int) -> list[Any]:
    return list(collection.order_by("__name__").limit(page_size).stream())


def _each_page(collection: Any, page_size: int):
    cursor = None
    while True:
        query = collection.order_by("__name__").limit(page_size)
        if cursor is not None:
            query = query.start_after(cursor)
        docs = list(query.stream())
        if not docs:
            break
        yield docs
        cursor = docs[-1]
        if len(docs) < page_size:
            break


def _ids(docs: list[Any]) -> list[str]:
    return [str(doc.id) for doc in docs]


def _page_stuck(collection: Any, previous: list[str], page_size: int) -> bool:
    if not previous:
        return False
    again = _ids(_first_page(collection, page_size))
    return bool(again) and again[0] == previous[0]


def _count_subcollections(snap: Any, page_size: int) -> int:
    total = 0
    for collection in snap.reference.collections():
        for page in _each_page(collection, page_size):
            for child in page:
                total += 1 + _count_subcollections(child, page_size)
    return total


def _history_query(client: Any, product_ids: list[str]) -> Any:
    return client.collection(PRICE_HISTORY).where(filter=FieldFilter("productId", "in", product_ids))


def _count_result(query: Any) -> int:
    """Server-side count. Avoids ordering price_history, which would need a composite index."""
    results = query.count(alias="n").get()
    for item in results:
        if isinstance(item, (list, tuple)):
            for part in item:
                value = getattr(part, "value", None)
                if value is not None:
                    return int(value)
        value = getattr(item, "value", None)
        if value is not None:
            return int(value)
    return 0


def _count_history(client: Any, parent_ids: list[str], page_size: int) -> int:
    del page_size
    total = 0
    for start in range(0, len(parent_ids), IN_LIMIT):
        chunk = parent_ids[start : start + IN_LIMIT]
        if chunk:
            total += _count_result(_history_query(client, chunk))
    return total


def _delete_doc(snap: Any, batcher: _Batcher, page_size: int) -> int:
    """Delete subcollections, then the document. Returns the subdocument count."""
    removed = 0
    for collection in list(snap.reference.collections()):
        while True:
            children = _first_page(collection, page_size)
            if not children:
                break
            seen = _ids(children)
            for child in children:
                removed += 1 + _delete_doc(child, batcher, page_size)
            batcher.flush()
            if _page_stuck(collection, seen, page_size):
                raise PurgeError(
                    f"Subcollection {collection.id} did not advance. Nothing further was deleted.",
                    status_code=500,
                )
    batcher.delete(snap.reference)
    return removed


def _delete_history(client: Any, parent_ids: list[str], batcher: _Batcher, page_size: int) -> tuple[int, int]:
    rows = 0
    nested = 0
    allowed_chunks: list[set[str]] = []
    for start in range(0, len(parent_ids), IN_LIMIT):
        chunk = parent_ids[start : start + IN_LIMIT]
        if chunk:
            allowed_chunks.append(set(chunk))
    for allowed in allowed_chunks:
        chunk = list(allowed)
        while True:
            docs = list(_history_query(client, chunk).limit(page_size).stream())
            if not docs:
                break
            first_id = str(docs[0].id)
            deleted = 0
            for doc in docs:
                product_id = str((doc.to_dict() or {}).get("productId") or "")
                if product_id not in allowed:
                    continue
                nested += _delete_doc(doc, batcher, page_size)
                rows += 1
                deleted += 1
            batcher.flush()
            if deleted == 0:
                break
            again = list(_history_query(client, chunk).limit(1).stream())
            if again and str(again[0].id) == first_id:
                raise PurgeError(
                    "Price history page did not advance. Nothing further was deleted.",
                    status_code=500,
                )
    return rows, nested


def _purge_parents(
    client: Any,
    *,
    collection_name: str,
    count_key: str,
    sub_key: str,
    page_size: int,
    status: dict[str, Any] | None,
    after_page: Callable[[int, str], None] | None,
) -> None:
    collection = client.collection(collection_name)
    page = 0
    while True:
        docs = _first_page(collection, page_size)
        if not docs:
            break
        page += 1
        seen = _ids(docs)
        batcher = _Batcher(client)
        history_rows, history_nested = _delete_history(client, seen, batcher, page_size)
        subdocs = 0
        for doc in docs:
            subdocs += _delete_doc(doc, batcher, page_size)
        batcher.flush()
        if status is not None:
            status[count_key] = int(status.get(count_key) or 0) + len(docs)
            status[sub_key] = int(status.get(sub_key) or 0) + subdocs
            status["priceHistory"] = int(status.get("priceHistory") or 0) + history_rows
            status["priceHistorySubcollectionDocs"] = (
                int(status.get("priceHistorySubcollectionDocs") or 0) + history_nested
            )
            status["page"] = page
            status["phase"] = collection_name
            _touch(client, status)
        logger.info(
            "catalog purge page %s phase=%s deleted_%s=%s deleted_subcollections=%s deleted_price_history=%s",
            page,
            collection_name,
            count_key,
            len(docs),
            subdocs,
            history_rows,
        )
        if _page_stuck(collection, seen, page_size):
            raise PurgeError(
                f"{collection_name} page did not advance. Nothing further was deleted.",
                status_code=500,
            )
        if after_page is not None:
            after_page(page, collection_name)


def _dry_run_counts(client: Any, page_size: int) -> dict[str, int]:
    counts = _empty_counts()
    for name, count_key, sub_key in (
        (PRODUCTS, "products", "productSubcollectionDocs"),
        (MARKETPLACE_ITEMS, "marketplaceItems", "marketplaceSubcollectionDocs"),
    ):
        for page in _each_page(client.collection(name), page_size):
            counts[count_key] += len(page)
            parent_ids = _ids(page)
            for snap in page:
                counts[sub_key] += _count_subcollections(snap, page_size)
            counts["priceHistory"] += _count_history(client, parent_ids, page_size)
    return counts


def run_catalog_purge(
    client: Any,
    *,
    apply: bool,
    claimed: bool = False,
    page_size: int = PAGE_SIZE,
    after_page: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """Count the catalog, or delete it in pages. Never copies the documents."""
    project_id = _require_project(client)
    page_size = max(1, min(int(page_size), PAGE_SIZE))
    if not apply:
        counts = _dry_run_counts(client, page_size)
        return {
            "ok": True,
            "dryRun": True,
            "state": "dry_run",
            "projectId": project_id,
            **counts,
            "deleted": _empty_counts(),
            "cloudinary": "left_in_place",
        }

    status = read_purge_status(client) if claimed else claim_purge(client)
    if not claimed:
        status = read_purge_status(client)
    try:
        _purge_parents(
            client,
            collection_name=PRODUCTS,
            count_key="products",
            sub_key="productSubcollectionDocs",
            page_size=page_size,
            status=status,
            after_page=after_page,
        )
        _purge_parents(
            client,
            collection_name=MARKETPLACE_ITEMS,
            count_key="marketplaceItems",
            sub_key="marketplaceSubcollectionDocs",
            page_size=page_size,
            status=status,
            after_page=after_page,
        )
    except Exception as exc:
        message = str(exc)[:500] or type(exc).__name__
        _mark_finished(client, status, error=message)
        raise

    finished = _mark_finished(client, status, error=None)
    counts = {key: int(finished.get(key) or 0) for key in _empty_counts()}
    logger.info("catalog purge finished %s", counts)
    return {
        "ok": True,
        "dryRun": False,
        "state": "done",
        "projectId": project_id,
        **counts,
        "deleted": counts,
        "page": int(finished.get("page") or 0),
        "cloudinary": "left_in_place",
    }


def _background_run(client: Any) -> None:
    try:
        run_catalog_purge(client, apply=True, claimed=True)
    except Exception as exc:
        logger.exception("catalog purge failed: %s", type(exc).__name__)
        try:
            current = read_purge_status(client)
            if current.get("state") == "running":
                _mark_finished(client, current, error=str(exc)[:500] or type(exc).__name__)
        except Exception:
            logger.exception("catalog purge could not record its error")


def begin_catalog_purge(client: Any) -> dict[str, Any]:
    """Claim the run and return. Deletion continues on a background thread."""
    status = claim_purge(client)
    thread = threading.Thread(
        target=_background_run,
        args=(client,),
        name="catalog-purge",
        daemon=True,
    )
    thread.start()
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Delete Ofertix products and Vender listings. No backup is written."
    )
    parser.add_argument("--dry-run", action="store_true", help="Print counts. Delete nothing.")
    parser.add_argument("--apply", action="store_true", help="Delete the catalog in pages.")
    args = parser.parse_args(argv)

    if args.dry_run == args.apply:
        print("Choose exactly one of --dry-run or --apply.", file=sys.stderr)
        return 2

    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
    from core.firebase import db

    if db is None:
        print(
            "Firebase is not configured. Set FIREBASE_CREDENTIALS_JSON or FIREBASE_KEY_PATH.",
            file=sys.stderr,
        )
        return 2

    try:
        result = run_catalog_purge(db, apply=args.apply)
    except PurgeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
