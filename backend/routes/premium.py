from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.auth import require_active_user
from services.premium_service import verify_app_store, verify_google_play

router = APIRouter(prefix="/api/premium", tags=["Premium"])


class GoogleReceipt(BaseModel):
    productId: str = Field(min_length=1, max_length=120)
    purchaseToken: str = Field(min_length=8, max_length=4096)


class AppleReceipt(BaseModel):
    productId: str = Field(min_length=1, max_length=120)
    receiptData: str = Field(min_length=8, max_length=200_000)


@router.post("/google")
async def verify_google(payload: GoogleReceipt, current_user: dict = Depends(require_active_user)):
    return verify_google_play(
        uid=current_user["uid"],
        product_id=payload.productId,
        purchase_token=payload.purchaseToken,
    )


@router.post("/apple")
async def verify_apple(payload: AppleReceipt, current_user: dict = Depends(require_active_user)):
    return verify_app_store(
        uid=current_user["uid"],
        receipt_data=payload.receiptData,
        product_id=payload.productId,
    )
