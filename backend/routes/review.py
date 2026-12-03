from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from core.auth import require_admin
from services.moderation_service import list_queue, review

router = APIRouter(prefix="/admin/review", tags=["Admin review"])


class ReviewAction(BaseModel):
    action: str = Field(pattern="^(approve|reject)$")


@router.get("")
async def review_queue(
    queue: str = Query(...),
    limit: int = Query(default=50, ge=1, le=100),
    current_user: dict = Depends(require_admin),
):
    return list_queue(queue, limit)


@router.post("/{queue}/{item_id}")
async def review_item(
    queue: str,
    item_id: str,
    payload: ReviewAction,
    current_user: dict = Depends(require_admin),
):
    return review(queue, item_id, payload.action, current_user.get("uid") or "")
