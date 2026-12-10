import asyncio

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.auth import require_active_user, require_user
from services.saved_items_service import detach_fcm_token, save_fcm_token

router = APIRouter(prefix="/api/devices", tags=["Devices"])


class FcmTokenIn(BaseModel):
    token: str = Field(min_length=10, max_length=4096)
    platform: str = Field(default="android", max_length=20)


@router.post("/fcm-token")
async def register_fcm_token(payload: FcmTokenIn, current_user: dict = Depends(require_active_user)):
    return await asyncio.to_thread(save_fcm_token, current_user["uid"], payload.token, payload.platform)


class FcmDetachIn(BaseModel):
    token: str = Field(min_length=10, max_length=4096)


@router.delete("/fcm-token")
async def unregister_fcm_token(payload: FcmDetachIn, current_user: dict = Depends(require_user)):
    # Only the authenticated account's copy of this exact token is removed.
    return await asyncio.to_thread(detach_fcm_token, current_user["uid"], payload.token)
