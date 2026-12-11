import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from core.auth import require_active_user
from services.account_service import delete_account, export_account
from services import contribution_policy

router = APIRouter(prefix="/api/account", tags=["Account"])


@router.get("/export")
async def export_my_account(current_user: dict = Depends(require_active_user)):
    """JSON copy of the signed-in person's stored account data."""
    return export_account(current_user["uid"])


@router.post("/delete")
async def delete_my_account(current_user: dict = Depends(require_active_user)):
    """Delete the signed-in account. A partial Firestore failure stays retryable."""
    result = delete_account(current_user["uid"])
    if result.get("retryable"):
        raise HTTPException(
            status_code=503,
            detail="Account deletion did not finish. Try again.",
        )
    return result


class ContributionAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1, max_length=80)


@router.get("/community-acceptance")
async def community_acceptance_status(current_user: dict = Depends(require_active_user)):
    return await asyncio.to_thread(contribution_policy.status, current_user["uid"])


@router.post("/community-acceptance")
async def accept_community_rules(
    payload: ContributionAcceptance,
    current_user: dict = Depends(require_active_user),
):
    return await asyncio.to_thread(
        contribution_policy.accept, current_user["uid"], payload.version
    )
