"""Backup and delete the Ofertix product catalog.

Deletes every document in ``products`` and ``marketplace_items``, their
subcollections, and ``price_history`` documents whose productId is one of
those products. Writes a JSON backup before any delete. Refuses to run
unless the connected Firestore project is ofertix-435a6.

Cloudinary files are left in place.

From the backend directory, with Firebase credentials in the environment:

    python scripts/purge_catalog.py --dry-run
    python scripts/purge_catalog.py --apply

The HTTP entry point is POST /api/jobs/purge-catalog with header
X-Job-Secret and body {"confirm":"DELETE-ALL-PRODUCTS"}.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

EXPECTED_PROJECT_ID = "ofertix-435a6"
CONFIRM_PHRASE = "DELETE-ALL-PRODUCTS"
PRODUCTS = "products"
MARKETPLACE_ITEMS = "marketplace_items"
PRICE_HISTORY = "price_history"
BACKUP_COLLECTION = "catalog_backups"
BATCH_LIMIT = 400
MAX_CHUNK_BYTES = 700_000
MAX_DOC_BYTES = 1_000_000


class PurgeError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        try:
            return isoformat()
        except Exception:
            return str(value)
    return str(value)


def _subcollection_count(nodes: list[dict[str, Any]]) -> int:
    total = 0
    for node in nodes:
        for children in (node.get("subcollections") or {}).values():
            total += len(children) + _subcollection_count(children)
    return total


def _export_snapshot(snap: Any) -> dict[str, Any]:
    subcollections: dict[str, list[dict[str, Any]]] = {}
    for collection in snap.reference.collections():
        children = [_export_snapshot(child) for child in collection.stream()]
        if children:
            subcollections[collection.id] = children
    return {
        "id": snap.id,
        "data": jsonable(snap.to_dict() or {}),
        "subcollections": subcollections,
    }


def _encoded_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _groups(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for item in items:
        if _encoded_size(item) > MAX_DOC_BYTES - 1024:
            raise PurgeError(
                f"Backup item {item.get('id') or ''} exceeds the Firestore document limit. "
                "Nothing was deleted.",
                status_code=413,
            )
        trial = current + [item]
        if current and _encoded_size({"items": trial}) > MAX_CHUNK_BYTES:
            groups.append(current)
            current = [item]
        else:
            current = trial
    if current:
        groups.append(current)
    return groups


class _Batcher:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.batch = client.batch()
        self.pending = 0
        self.deleted = 0

    def delete(self, ref: Any) -> None:
        self.batch.delete(ref)
        self.pending += 1
        self.deleted += 1
        if self.pending >= BATCH_LIMIT:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            self.batch.commit()
            self.batch = self.client.batch()
            self.pending = 0


def _delete_tree(snap: Any, batcher: _Batcher) -> None:
    for collection in list(snap.reference.collections()):
        for child in list(collection.stream()):
            _delete_tree(child, batcher)
    batcher.delete(snap.reference)


def _write_local_backup(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".partial")
    partial.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    partial.replace(path)


def _store_firestore_backup(client: Any, backup_id: str, payload: dict[str, Any]) -> int:
    pieces: list[dict[str, Any]] = []
    for kind in (PRODUCTS, MARKETPLACE_ITEMS, PRICE_HISTORY):
        for group in _groups(payload[kind]):
            pieces.append({"kind": kind, "items": group})

    collection = client.collection(BACKUP_COLLECTION)
    batch = client.batch()
    pending = 0
    for index, piece in enumerate(pieces):
        body = {
            "backupId": backup_id,
            "chunk": index,
            "kind": piece["kind"],
            "items": piece["items"],
        }
        if _encoded_size(body) > MAX_DOC_BYTES:
            raise PurgeError(
                "A backup chunk exceeds the Firestore document limit. Nothing was deleted.",
                status_code=413,
            )
        batch.set(collection.document(f"{backup_id}_chunk_{index:04d}"), body)
        pending += 1
        if pending >= BATCH_LIMIT:
            batch.commit()
            batch = client.batch()
            pending = 0

    batch.set(
        collection.document(backup_id),
        {
            "backupId": backup_id,
            "createdAt": payload["createdAt"],
            "projectId": payload["projectId"],
            "counts": payload["counts"],
            "chunkCount": len(pieces),
            "complete": True,
        },
    )
    batch.commit()
    return len(pieces)


def _project_id(client: Any) -> str:
    project = getattr(client, "project", None) or ""
    return str(project)


def run_catalog_purge(
    client: Any,
    *,
    apply: bool,
    backup_path: Path | None = None,
    store_firestore_backup: bool = False,
) -> dict[str, Any]:
    """Export the catalog. Delete it only when apply is true and the backup is stored."""
    project_id = _project_id(client)
    if project_id != EXPECTED_PROJECT_ID:
        raise PurgeError(
            f"Refusing to purge Firestore project {project_id or '(unknown)'}. "
            f"Expected {EXPECTED_PROJECT_ID}.",
            status_code=409,
        )

    product_snaps = list(client.collection(PRODUCTS).stream())
    item_snaps = list(client.collection(MARKETPLACE_ITEMS).stream())
    products = [_export_snapshot(snap) for snap in product_snaps]
    items = [_export_snapshot(snap) for snap in item_snaps]
    product_ids = {row["id"] for row in products}

    history_snaps: list[Any] = []
    if product_ids:
        for snap in client.collection(PRICE_HISTORY).stream():
            data = snap.to_dict() or {}
            if str(data.get("productId") or "") in product_ids:
                history_snaps.append(snap)
    history = [_export_snapshot(snap) for snap in history_snaps]

    counts = {
        "products": len(products),
        "productSubcollectionDocs": _subcollection_count(products),
        "marketplaceItems": len(items),
        "marketplaceSubcollectionDocs": _subcollection_count(items),
        "priceHistory": len(history),
        "priceHistorySubcollectionDocs": _subcollection_count(history),
    }
    result: dict[str, Any] = {
        "ok": True,
        "dryRun": not apply,
        "projectId": project_id,
        **counts,
        "deleted": {
            "products": 0,
            "productSubcollectionDocs": 0,
            "marketplaceItems": 0,
            "marketplaceSubcollectionDocs": 0,
            "priceHistory": 0,
            "priceHistorySubcollectionDocs": 0,
        },
        "backupFile": None,
        "backupId": None,
        "chunks": 0,
        "cloudinary": "left_in_place",
    }
    if not apply:
        return result

    if backup_path is None:
        raise PurgeError("Apply requires a local backup path. Nothing was deleted.", status_code=400)

    created_at = datetime.now(timezone.utc).isoformat()
    backup_id = "purge_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    payload = {
        "backupId": backup_id,
        "createdAt": created_at,
        "projectId": project_id,
        "counts": counts,
        "products": products,
        "marketplace_items": items,
        "price_history": history,
    }
    try:
        _write_local_backup(backup_path, payload)
    except OSError as exc:
        raise PurgeError(
            f"Backup file could not be written. Nothing was deleted. {type(exc).__name__}",
            status_code=500,
        ) from exc
    result["backupFile"] = str(backup_path)
    result["backupId"] = backup_id

    if store_firestore_backup:
        result["chunks"] = _store_firestore_backup(client, backup_id, payload)

    batcher = _Batcher(client)
    for snap in product_snaps:
        _delete_tree(snap, batcher)
    for snap in item_snaps:
        _delete_tree(snap, batcher)
    for snap in history_snaps:
        _delete_tree(snap, batcher)
    batcher.flush()

    result["deleted"] = {
        "products": counts["products"],
        "productSubcollectionDocs": counts["productSubcollectionDocs"],
        "marketplaceItems": counts["marketplaceItems"],
        "marketplaceSubcollectionDocs": counts["marketplaceSubcollectionDocs"],
        "priceHistory": counts["priceHistory"],
        "priceHistorySubcollectionDocs": counts["priceHistorySubcollectionDocs"],
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backup and delete Ofertix products and Vender listings.")
    parser.add_argument("--dry-run", action="store_true", help="Print counts. Write and delete nothing.")
    parser.add_argument("--apply", action="store_true", help="Write a JSON backup, then delete in batches.")
    parser.add_argument("--backup", default=None, help="Backup JSON path used with --apply.")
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

    backup_path = None
    if args.apply:
        if args.backup:
            backup_path = Path(args.backup)
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = BASE_DIR / "data" / "purge_backups" / f"catalog_purge_{stamp}.json"

    try:
        result = run_catalog_purge(
            db,
            apply=args.apply,
            backup_path=backup_path,
            store_firestore_backup=args.apply,
        )
    except PurgeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
