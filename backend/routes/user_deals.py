from fastapi import APIRouter, Depends, HTTPException, Query

from core.auth import is_admin_user, optional_user, require_active_user, require_admin
from schemas.user_deal_schema import UserDealCreate, UserDealListResponse, UserDealOut
from services.user_deal_service import user_deal_service

router = APIRouter(prefix='/user-deals', tags=['User Generated Deals'])


_PUBLIC_DEAL_STATUS = "approved"
_DEAL_STATUSES = {"pending", "approved", "rejected"}


@router.get('', response_model=UserDealListResponse)
async def list_user_deals(
    country: str | None = Query(default=None),
    city: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    current_user: dict | None = Depends(optional_user),
):
    # The public feed only shows deals an admin has approved. Pending and
    # rejected deals stay in the moderation queue.
    requested = (status or "").strip().lower()
    if requested and requested not in _DEAL_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid deal status")
    if requested and requested != _PUBLIC_DEAL_STATUS:
        if current_user is None:
            raise HTTPException(status_code=401, detail="Missing Authorization header")
        if not await is_admin_user(current_user):
            raise HTTPException(status_code=403, detail="Admin access required")
        effective_status = requested
    else:
        effective_status = _PUBLIC_DEAL_STATUS
    return user_deal_service.list(country=country, city=city, status=effective_status, limit=limit)


@router.post('', response_model=UserDealOut)
async def create_user_deal(payload: UserDealCreate, current_user: dict = Depends(require_active_user)):
    name = current_user.get('name') or current_user.get('email', '').split('@')[0] or 'User'
    secured = payload.model_copy(update={'creator_id': current_user['uid'], 'creator_name': name})
    return user_deal_service.create(secured)


@router.post('/{deal_id}/moderate', response_model=UserDealOut)
async def moderate_user_deal(
    deal_id: str,
    status: str = Query(..., pattern='^(pending|approved|rejected)$'),
    current_user: dict = Depends(require_admin),
):
    item = user_deal_service.moderate(deal_id=deal_id, status=status)
    if not item:
        raise HTTPException(status_code=404, detail='User deal not found')
    return item
