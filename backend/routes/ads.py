from typing import Optional

from fastapi import APIRouter, Query, Request

from core.public_rate_limit import enforce_public_rate_limit
from services.ad_revenue_service import AdRevenueService
from services.banner_ad_service import banner_ad_service

router = APIRouter(prefix="/ads", tags=["ads"])
service = AdRevenueService()


@router.post("/impression")
def track_impression(payload: dict, request: Request):
    enforce_public_rate_limit(request, bucket="ads", limit=60, window_seconds=60)
    return service.track_event(payload.get("slot", "unknown"), "impression")


@router.post("/click")
def track_click(payload: dict, request: Request):
    enforce_public_rate_limit(request, bucket="ads", limit=60, window_seconds=60)
    return service.track_event(payload.get("slot", "unknown"), "click")


@router.get("/banners")
def list_active_banners(
    request: Request,
    placement: Optional[str] = None,
    country: Optional[str] = None,
    limit: int = Query(default=20, ge=1, le=50),
):
    """Active banners for the app. Inactive and scheduled-off ads are omitted."""
    enforce_public_rate_limit(request, bucket="ads", limit=60, window_seconds=60)
    items = banner_ad_service.list_active(placement=placement, country=country, limit=limit)
    return {"items": items, "count": len(items)}


@router.get("/revenue/estimate")
def estimate_revenue(
    slot: str = "home_banner_top",
    impressions: int = Query(default=10000, ge=0),
    rpm: Optional[float] = None,
    clicks: int = Query(default=0, ge=0),
):
    return service.estimate(slot=slot, impressions=impressions, rpm=rpm, clicks=clicks)
