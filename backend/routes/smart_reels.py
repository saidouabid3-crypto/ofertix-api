import asyncio

from cloudinary.exceptions import Error as CloudinaryError
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile

from pydantic import ValidationError

from core.auth import is_admin_user, optional_user, require_active_user
from core.public_rate_limit import enforce_public_rate_limit
from schemas.smart_reel_schema import (
    SmartReelCommentCreate,
    SmartReelCommentOut,
    SmartReelCreate,
    SmartReelFeedResponse,
    SmartReelFields,
    SmartReelMessageCreate,
    SmartReelMessageOut,
    SmartReelOut,
    SmartReelUpdate,
)
from services.cloudinary_upload_service import cloudinary_upload_service
from services.block_service import blocked_ids, hides_author
from services.smart_reel_service import smart_reel_service

from services.contribution_policy import require_for_upload

router = APIRouter(prefix='/smart-reels', tags=['Smart Reels'])

_VIDEO_MAX_BYTES = 80 * 1024 * 1024


async def _validate_upload_size(upload: UploadFile, max_bytes: int) -> None:
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail='Video exceeds the 80 MiB limit')
    if total == 0:
        raise HTTPException(status_code=400, detail='Empty video upload')
    await upload.seek(0)


@router.get('/feed', response_model=SmartReelFeedResponse)
async def get_smart_reels_feed(
    limit: int = Query(default=10, ge=1, le=20),
    cursor: str | None = None,
    viewer_id: str | None = Query(default=None),
    current_user: dict | None = Depends(optional_user),
):
    feed = smart_reel_service.get_feed(limit=limit, cursor=cursor, viewer_id=viewer_id)
    viewer = current_user if isinstance(current_user, dict) else None
    uid = str((viewer or {}).get("uid") or "")
    blocked = blocked_ids(uid)
    if blocked:
        feed["items"] = [item for item in feed.get("items") or [] if not hides_author(item, blocked)]
    return feed


@router.post('', response_model=SmartReelOut)
async def create_smart_reel(
    payload: SmartReelCreate,
    current_user: dict = Depends(require_active_user),
):
    await asyncio.to_thread(require_for_upload, current_user["uid"])
    return smart_reel_service.create_reel(payload, current_user=current_user)


@router.post('/upload', response_model=SmartReelOut)
async def upload_smart_reel(
    video: UploadFile = File(...),
    title: str = Form(...),
    description: str = Form(''),
    store: str = Form(...),
    current_price: float = Form(...),
    old_price: Optional[float] = Form(None),
    currency: str = Form('EUR'),
    affiliate_url: Optional[str] = Form(None),
    product_id: Optional[str] = Form(None),
    current_user: dict = Depends(require_active_user),
):
    await asyncio.to_thread(require_for_upload, current_user["uid"])
    if not video.content_type or not video.content_type.startswith('video/'):
        raise HTTPException(status_code=400, detail='Only video files are allowed')

    # Validate metadata before contacting media storage. The original
    # SpooledTemporaryFile is streamed in chunks rather than buffered twice.
    try:
        fields = SmartReelFields(
            title=title,
            description=description,
            store=store,
            current_price=current_price,
            old_price=old_price,
            currency=currency,
            affiliate_url=affiliate_url,
            product_id=product_id,
        )
    except ValidationError:
        raise HTTPException(status_code=422, detail='Invalid reel details') from None
    await _validate_upload_size(video, _VIDEO_MAX_BYTES)

    try:
        upload_result = await asyncio.to_thread(cloudinary_upload_service.upload_reel_video, video)
    except CloudinaryError:
        # Never pass provider errors (which may contain account names or URLs)
        # directly to the mobile app.
        raise HTTPException(status_code=502, detail='Video storage rejected the upload') from None
    video_url = upload_result.get('secure_url')
    if not video_url:
        raise HTTPException(status_code=502, detail='Video storage returned no URL')

    try:
        payload = SmartReelCreate(**fields.model_dump(), video_url=video_url)
    except ValidationError:
        raise HTTPException(status_code=502, detail='Video storage returned an invalid URL') from None
    return await asyncio.to_thread(
        smart_reel_service.create_reel,
        payload,
        current_user=current_user,
        verified_admin_upload=await is_admin_user(current_user),
    )


@router.patch('/{reel_id}', response_model=SmartReelOut)
async def update_smart_reel(
    reel_id: str,
    payload: SmartReelUpdate,
    current_user: dict = Depends(require_active_user),
):
    await asyncio.to_thread(require_for_upload, current_user["uid"])
    reel = smart_reel_service.update_reel(
        reel_id=reel_id,
        payload=payload,
        current_user=current_user,
    )

    if not reel:
        raise HTTPException(status_code=404, detail='Smart reel not found or forbidden')

    return reel


@router.delete('/{reel_id}')
async def delete_smart_reel(
    reel_id: str,
    current_user: dict = Depends(require_active_user),
):
    ok = smart_reel_service.delete_reel(reel_id=reel_id, current_user=current_user)

    if not ok:
        raise HTTPException(status_code=404, detail='Smart reel not found or forbidden')

    return {'ok': True, 'deleted': True, 'reel_id': reel_id}


@router.post('/{reel_id}/view')
async def track_view(reel_id: str, request: Request):
    enforce_public_rate_limit(request, bucket="reel-view", limit=40, window_seconds=60)
    reel = smart_reel_service.track_view(reel_id)

    if not reel:
        raise HTTPException(status_code=404, detail='Smart reel not found')

    return {'ok': True, 'views': reel['views']}


@router.post('/{reel_id}/like')
async def like_reel(
    reel_id: str,
    current_user: dict = Depends(require_active_user),
):
    result = smart_reel_service.like(reel_id, viewer_id=current_user['uid'])
    if result is None:
        raise HTTPException(status_code=404, detail='Smart reel not found')
    return {'ok': True, 'is_liked': result.get('is_liked', False), 'likes': result.get('likes', 0)}


@router.post('/{reel_id}/click')
async def click_reel(reel_id: str, request: Request):
    enforce_public_rate_limit(request, bucket="reel-click", limit=40, window_seconds=60)
    reel = smart_reel_service.click(reel_id)

    if not reel:
        raise HTTPException(status_code=404, detail='Smart reel not found')

    return {'ok': True, 'clicks': reel['clicks']}


@router.post('/{reel_id}/save')
async def save_reel(
    reel_id: str,
    current_user: dict = Depends(require_active_user),
):
    result = smart_reel_service.save(reel_id, viewer_id=current_user['uid'])
    if result is None:
        raise HTTPException(status_code=404, detail='Smart reel not found')
    return {'ok': True, 'is_saved': result.get('is_saved', False), 'saves': result.get('saves', 0)}


@router.post('/{reel_id}/report')
async def report_reel(
    reel_id: str,
    current_user: dict = Depends(require_active_user),
):
    result = smart_reel_service.report(reel_id, viewer_id=current_user['uid'])
    return {'ok': True, 'reports': result.get('reports', 0), 'already_reported': result.get('already_reported', False)}


@router.post('/{reel_id}/message', response_model=SmartReelMessageOut)
async def message_creator(
    reel_id: str,
    payload: SmartReelMessageCreate,
    current_user: dict = Depends(require_active_user),
):
    try:
        message = smart_reel_service.send_message(
            reel_id=reel_id,
            payload=payload,
            current_user=current_user,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not message:
        raise HTTPException(status_code=404, detail='Smart reel not found')

    return message


@router.get('/{reel_id}/comments')
async def get_comments(reel_id: str, limit: int = Query(default=50, ge=1, le=100)):
    return smart_reel_service.get_comments(reel_id=reel_id, limit=limit)


@router.post('/{reel_id}/comments', response_model=SmartReelCommentOut)
async def add_comment(
    reel_id: str,
    payload: SmartReelCommentCreate,
    current_user: dict = Depends(require_active_user),
):
    comment = smart_reel_service.add_comment(
        reel_id=reel_id,
        text=payload.text,
        current_user=current_user,
    )

    if not comment:
        raise HTTPException(status_code=404, detail='Smart reel not found')

    return comment


@router.post('/creators/{creator_id}/follow')
async def follow_creator(
    creator_id: str,
    current_user: dict = Depends(require_active_user),
):
    return smart_reel_service.follow_creator(
        creator_id=creator_id,
        current_user=current_user,
    )
