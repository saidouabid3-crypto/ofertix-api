from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.auth import require_active_user
from services.saved_items_service import save_fcm_token

router = APIRouter(prefix="/api/devices", tags=["Devices"])


class FcmTokenIn(BaseModel):
    token: str = Field(min_length=10, max_length=4096)
    platform: str = Field(default="android", max_length=20)


@router.post("/fcm-token")
async def register_fcm_token(payload: FcmTokenIn, current_user: dict = Depends(require_active_user)):
    return save_fcm_token(current_user["uid"], payload.token, payload.platform)
