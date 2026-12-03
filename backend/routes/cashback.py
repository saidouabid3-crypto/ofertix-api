import os

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/cashback", tags=["Cashback"])


@router.get("")
async def cashback_status():
    enabled = os.getenv("CASHBACK_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    provider = os.getenv("CASHBACK_PROVIDER", "").strip()
    if not enabled or not provider:
        raise HTTPException(
            status_code=503,
            detail="Cashback is not available yet. Purchases are not tracked and nothing can be paid out.",
        )
    raise HTTPException(
        status_code=503,
        detail="Cashback provider is named but no payout adapter is configured.",
    )
