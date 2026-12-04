"""Hide obvious test reels. Does not delete them.

Dry-run unless both --apply and --confirm HIDE-TEST-REELS are passed.
Matched reels are marked status=hidden and visibleToUsers=false.

    python scripts/hide_test_reels.py
    python scripts/hide_test_reels.py --apply --confirm HIDE-TEST-REELS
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
from services.reel_visibility import hide_test_reel_update, is_obvious_test_reel

CONFIRM = "HIDE-TEST-REELS"


def main() -> None:
    parser = argparse.ArgumentParser(description="Hide obvious test reels without deleting them.")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", default="")
    args = parser.parse_args()
    if db is None:
        raise SystemExit("Firestore is not configured")
    if args.apply and args.confirm != CONFIRM:
        raise SystemExit(f"Refusing to write without --confirm {CONFIRM}")

    matched = []
    updated = 0
    batch = db.batch() if args.apply else None
    pending = 0
    for doc in db.collection("smart_reels").stream():
        data = doc.to_dict() or {}
        if not is_obvious_test_reel(data):
            continue
        matched.append({"id": doc.id, "title": data.get("title"), "store": data.get("store"), "status": data.get("status")})
        if not args.apply:
            continue
        batch.update(doc.reference, hide_test_reel_update())
        pending += 1
        updated += 1
        if pending >= 400:
            batch.commit()
            batch = db.batch()
            pending = 0
    if args.apply and pending:
        batch.commit()
    print(json.dumps({"mode": "apply" if args.apply else "dry-run", "matched": len(matched), "updated": updated, "examples": matched[:12]}, indent=2))


if __name__ == "__main__":
    main()
