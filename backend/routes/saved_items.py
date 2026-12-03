from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.auth import require_active_user
from services.saved_items_service import (
    delete_favorite,
    delete_watchlist,
    list_favorites,
    list_watchlist,
    save_favorite,
    save_watchlist,
)

router = APIRouter(tags=["Saved items"])


class ProductRef(BaseModel):
    productId: str = Field(min_length=1, max_length=200)


@router.get("/api/favorites")
async def get_favorites(current_user: dict = Depends(require_active_user)):
    return list_favorites(current_user["uid"])


@router.post("/api/favorites")
async def add_favorite(payload: ProductRef, current_user: dict = Depends(require_active_user)):
    return save_favorite(current_user["uid"], payload.productId.strip())


@router.delete("/api/favorites/{product_id}")
async def remove_favorite(product_id: str, current_user: dict = Depends(require_active_user)):
    return delete_favorite(current_user["uid"], product_id)


@router.get("/api/watchlist")
async def get_watchlist(current_user: dict = Depends(require_active_user)):
    return list_watchlist(current_user["uid"])


@router.post("/api/watchlist")
async def add_watchlist(payload: ProductRef, current_user: dict = Depends(require_active_user)):
    return save_watchlist(current_user["uid"], payload.productId.strip())


@router.delete("/api/watchlist/{product_id}")
async def remove_watchlist(product_id: str, current_user: dict = Depends(require_active_user)):
    return delete_watchlist(current_user["uid"], product_id)
