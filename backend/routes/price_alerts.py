from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from core.auth import require_active_user
from services.price_alert_service import price_alert_service

router = APIRouter(prefix="/api/price-alerts", tags=["Price alerts"])


class PriceAlertCreate(BaseModel):
    productId: str = Field(min_length=1, max_length=200)
    targetPrice: float | None = Field(default=None, gt=0, le=1_000_000)
    currency: str = Field(default="EUR", min_length=3, max_length=3)
    countryCode: str = Field(default="es", max_length=8)


@router.get("")
async def list_price_alerts(
    limit: int = Query(default=50, ge=1, le=100),
    current_user: dict = Depends(require_active_user),
):
    return price_alert_service.list_for_user(user=current_user, limit=limit)


@router.post("")
async def create_price_alert(
    payload: PriceAlertCreate,
    current_user: dict = Depends(require_active_user),
):
    return price_alert_service.create(
        user=current_user,
        product_id=payload.productId,
        target_price=payload.targetPrice,
        currency=payload.currency,
        country_code=payload.countryCode,
    )


@router.delete("/{alert_id}")
async def delete_price_alert(
    alert_id: str,
    current_user: dict = Depends(require_active_user),
):
    return price_alert_service.delete(user=current_user, alert_id=alert_id)
