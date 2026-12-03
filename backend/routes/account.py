from fastapi import APIRouter, Depends

from core.auth import require_active_user
from services.account_service import delete_account, export_account

router = APIRouter(prefix="/api/account", tags=["Account"])


@router.get("/export")
async def export_my_account(current_user: dict = Depends(require_active_user)):
    return export_account(current_user["uid"])


@router.post("/delete")
async def delete_my_account(current_user: dict = Depends(require_active_user)):
    return delete_account(current_user["uid"])
