"""Recategorize stored products. Dry-run unless --apply is passed.

Does not delete Firestore documents. Writes only category fields.

    python scripts/recategorize_catalog.py
    python scripts/recategorize_catalog.py --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.firebase import db
from services.catalog_recategorize import apply_recategorize


def main() -> None:
    parser = argparse.ArgumentParser(description="Recategorize catalog products from their real category fields.")
    parser.add_argument("--apply", action="store_true", help="Write category fields. Omit for a dry run.")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        raise SystemExit("--limit must be positive")
    if db is None:
        raise SystemExit("Firestore is not configured")

    query = db.collection("products")
    if args.limit is not None:
        query = query.limit(args.limit)
    report = apply_recategorize(
        query.stream(),
        apply=bool(args.apply),
        batch_factory=db.batch,
    )
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
