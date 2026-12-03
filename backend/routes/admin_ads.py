"""Admin create, update, and delete for banner ads."""

from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from core.auth import require_admin
from services.banner_ad_service import banner_ad_service

router = APIRouter(prefix="/admin/ads", tags=["Admin ads"])


class BannerAdIn(BaseModel):
    title: str
    description: str = ""
    placement: str = "home_top"
    type: str = "banner"
    trackingUrl: Optional[str] = None
    trackingLink: Optional[str] = None
    landingPage: Optional[str] = None
    mediaUrl: str = ""
    thumbnailUrl: str = ""
    impressionUrl: str = ""
    countryCode: str = "global"
    priority: int = 10
    isActive: bool = True
    startAt: Optional[str] = None
    endAt: Optional[str] = None
    clicks: int = 0
    impressions: int = 0
    creativeName: str = ""
    width: Optional[int] = None
    height: Optional[int] = None


class BannerAdPatch(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    placement: Optional[str] = None
    type: Optional[str] = None
    trackingUrl: Optional[str] = None
    trackingLink: Optional[str] = None
    landingPage: Optional[str] = None
    mediaUrl: Optional[str] = None
    thumbnailUrl: Optional[str] = None
    impressionUrl: Optional[str] = None
    countryCode: Optional[str] = None
    priority: Optional[int] = None
    isActive: Optional[bool] = None
    startAt: Optional[str] = None
    endAt: Optional[str] = None
    clicks: Optional[int] = None
    impressions: Optional[int] = None
    creativeName: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None


@router.get("")
def list_ads(
    placement: Optional[str] = None,
    active: Optional[bool] = None,
    limit: int = Query(default=100, ge=1, le=200),
    _admin: dict = Depends(require_admin),
):
    items = banner_ad_service.list_admin(placement=placement, active=active, limit=limit)
    return {"items": items, "count": len(items)}


@router.post("")
def create_ad(payload: BannerAdIn, _admin: dict = Depends(require_admin)):
    return banner_ad_service.create(payload.model_dump(exclude_none=True))


@router.patch("/{ad_id}")
def update_ad(ad_id: str, payload: BannerAdPatch, _admin: dict = Depends(require_admin)):
    return banner_ad_service.update(ad_id, payload.model_dump(exclude_unset=True))


@router.delete("/{ad_id}")
def delete_ad(ad_id: str, _admin: dict = Depends(require_admin)):
    return banner_ad_service.delete(ad_id)
