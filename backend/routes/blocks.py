from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.auth import require_active_user
from services.block_service import create_block, delete_block, get_block, list_blocks

router = APIRouter(prefix="/api/moderation/blocks", tags=["Blocks"])


class BlockCreate(BaseModel):
    userId: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=200)


@router.get("")
async def list_my_blocks(current_user: dict = Depends(require_active_user)):
    return list_blocks(current_user["uid"])


@router.post("")
async def block_user(payload: BlockCreate, current_user: dict = Depends(require_active_user)):
    return create_block(current_user["uid"], payload.userId, payload.reason)


@router.get("/{user_id}")
async def get_my_block(user_id: str, current_user: dict = Depends(require_active_user)):
    return get_block(current_user["uid"], user_id)


@router.delete("/{user_id}")
async def unblock_user(user_id: str, current_user: dict = Depends(require_active_user)):
    return delete_block(current_user["uid"], user_id)
