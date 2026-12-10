import asyncio

from fastapi import APIRouter, Depends, HTTPException

from core.auth import require_active_user, require_recent_user
from services.account_service import delete_account, export_account

router = APIRouter(prefix="/api/account", tags=["Account"])


@router.get("/export")
async def export_my_account(current_user: dict = Depends(require_active_user)):
    """JSON copy of the signed-in person's stored account data."""
    return await asyncio.to_thread(export_account, current_user["uid"])


@router.post("/delete")
async def delete_my_account(current_user: dict = Depends(require_recent_user)):
    """Delete the signed-in account. A partial Firestore failure stays retryable."""
    result = await asyncio.to_thread(delete_account, current_user["uid"])
    if result.get("retryable"):
        raise HTTPException(
            status_code=503,
            detail="Account deletion did not finish. Try again.",
        )
    return result
