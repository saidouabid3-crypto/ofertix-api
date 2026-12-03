import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict

from core.firebase import db

logger = logging.getLogger("ofertix.ads")
_SLOT_RE = re.compile(r"^[a-z0-9_]{1,64}$")

DEFAULT_RPM = {
    "home_banner_top": 1.50,
    "marketplace_sponsored_top": 1.80,
    "product_detail_native": 2.20,
    "coupons_sponsored": 1.70,
    "feed_native": 2.50,
}


class AdRevenueService:
    def track_event(self, slot: str, event_type: str) -> Dict[str, Any]:
        clean_slot = str(slot or "unknown").strip().lower()
        if not _SLOT_RE.match(clean_slot):
            clean_slot = "unknown"
        clean_type = event_type if event_type in {"impression", "click"} else "impression"
        if db is None:
            logger.warning("ad event dropped; firebase not configured")
            return {"ok": True, "stored": False, "slot": clean_slot, "type": clean_type}
        now = datetime.now(timezone.utc)
        try:
            db.collection("ad_events").document().set({
                "slot": clean_slot,
                "type": clean_type,
                "createdAt": now,
                "day": now.strftime("%Y-%m-%d"),
            })
        except Exception:
            logger.exception("ad event write failed")
            return {"ok": True, "stored": False, "slot": clean_slot, "type": clean_type}
        return {"ok": True, "stored": True, "slot": clean_slot, "type": clean_type}

    def estimate(self, slot: str, impressions: int, rpm: float | None = None, clicks: int = 0) -> Dict[str, Any]:
        clean_slot = str(slot or "unknown").strip().lower()
        if not _SLOT_RE.match(clean_slot):
            clean_slot = "unknown"
        default_rpm = DEFAULT_RPM.get(clean_slot, 1.50)
        try:
            final_rpm = float(default_rpm if rpm is None else rpm)
        except (TypeError, ValueError):
            final_rpm = default_rpm
        final_rpm = max(0.0, min(final_rpm, 1000.0))
        safe_impressions = max(0, min(int(impressions), 10_000_000))
        safe_clicks = max(0, min(int(clicks), safe_impressions or 10_000_000))
        revenue = (safe_impressions / 1000) * final_rpm
        impressions = safe_impressions
        clicks = safe_clicks
        slot = clean_slot
        ctr = (clicks / impressions * 100) if impressions > 0 else 0
        return {
            "slot": slot,
            "impressions": impressions,
            "clicks": clicks,
            "ctr": round(ctr, 2),
            "rpm": final_rpm,
            "estimatedRevenue": round(revenue, 2),
            "currency": "EUR",
        }
