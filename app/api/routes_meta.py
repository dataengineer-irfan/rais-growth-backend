import asyncio
import os
import subprocess
import tempfile
import time
from typing import Dict, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes_youtube import download_drive_video_bytes
from app.core.config import settings
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import YouTubeQueueItem
from app.schemas.schemas import (
    MetaConnectRequest,
    MetaPublishRequest,
    MetaStatusResponse,
    YouTubeQueueItemRead,
)
from app.services.meta_service import MetaService

router = APIRouter(prefix="/meta", tags=["Meta Graph API (Instagram & Facebook)"])


@router.get("/status", response_model=MetaStatusResponse, dependencies=[Depends(require_admin)])
async def get_meta_status(db: AsyncSession = Depends(get_db)):
    """Returns genuine Meta Graph API connection status for linked Facebook Page & Instagram Business Account."""
    return await MetaService.get_status(db)


@router.post("/connect", response_model=MetaStatusResponse, dependencies=[Depends(require_admin)])
async def connect_meta_account(
    payload: MetaConnectRequest, db: AsyncSession = Depends(get_db)
):
    """Verifies a Meta User or Page Access Token live against Graph API v21.0 and stores it encrypted."""
    try:
        return await MetaService.verify_and_connect(
            db=db,
            access_token=payload.access_token,
            page_id=payload.page_id,
            ig_user_id=payload.ig_user_id,
        )
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/disconnect", dependencies=[Depends(require_admin)])
async def disconnect_meta_account(db: AsyncSession = Depends(get_db)):
    """Clears stored Meta Page Access Token credentials from the local database."""
    await MetaService.disconnect(db)
    return {
        "status": "DISCONNECTED",
        "connected": False,
        "message": "Meta Facebook Page & Instagram connection cleared.",
    }


# Short-lived cache prevents repeated Drive downloads + ffmpeg remuxing when Meta issues HEAD + Range GETs.
_MEDIA_STREAM_CACHE: Dict[Tuple[str, int], Tuple[float, bytes]] = {}
_MEDIA_CACHE_TTL_SECONDS = 300


def _remux_mp4_strip_edit_lists(video_bytes: bytes) -> bytes:
    """
    Strip MP4 edit lists (edts/elst) and move moov atom to the front when present.
    Veo-generated MP4s embed edit lists that Meta's Reels API rejects with error 2207077;
    stream-copy remuxing fixes the container without re-encoding or changing video pixels.
    """
    moov_pos = video_bytes.find(b"moov")
    mdat_pos = video_bytes.find(b"mdat")
    needs_fix = (
        b"edts" in video_bytes
        or b"elst" in video_bytes
        or (0 <= mdat_pos < moov_pos)
    )
    if not needs_fix:
        return video_bytes

    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return video_bytes

    with tempfile.TemporaryDirectory(prefix="meta_remux_") as tmpdir:
        in_path = os.path.join(tmpdir, "in.mp4")
        out_path = os.path.join(tmpdir, "out.mp4")
        with open(in_path, "wb") as f:
            f.write(video_bytes)
        proc = subprocess.run(
            [
                ffmpeg_exe,
                "-y",
                "-i",
                in_path,
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-use_editlist",
                "0",
                out_path,
            ],
            capture_output=True,
            timeout=60,
        )
        if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            with open(out_path, "rb") as f:
                return f.read()
    return video_bytes


def _parse_byte_range(range_header: str, total_size: int) -> Optional[Tuple[int, int]]:
    """Parse an HTTP `bytes=...` Range header into inclusive `(start, end)` offsets, or None if invalid."""
    if not range_header.lower().startswith("bytes=") or total_size <= 0:
        return None
    spec = range_header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:
            suffix = int(end_s)
            if suffix <= 0:
                return None
            return max(0, total_size - suffix), total_size - 1
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
    except ValueError:
        return None
    if start < 0 or start >= total_size or end < start:
        return None
    return start, min(end, total_size - 1)


async def _get_normalized_meta_video(drive_file_id: str, db: AsyncSession) -> bytes:
    """Downloads a Drive MP4 (using short-lived normalized cache) and strips edit lists for Meta ingestion."""
    raw_bytes = await download_drive_video_bytes(drive_file_id, db)
    cache_key = (drive_file_id, len(raw_bytes))
    now = time.monotonic()
    cached = _MEDIA_STREAM_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _MEDIA_CACHE_TTL_SECONDS:
        return cached[1]

    normalized = await asyncio.to_thread(_remux_mp4_strip_edit_lists, raw_bytes)
    if len(_MEDIA_STREAM_CACHE) >= 2:
        _MEDIA_STREAM_CACHE.clear()
    _MEDIA_STREAM_CACHE[cache_key] = (now, normalized)
    return normalized


@router.api_route("/media-stream/{drive_file_id}", methods=["GET", "HEAD"])
async def stream_drive_video_for_meta(
    drive_file_id: str,
    request: Request,
    exp: int = Query(..., description="Unix expiry timestamp"),
    sig: str = Query(..., description="HMAC-SHA256 signature"),
    db: AsyncSession = Depends(get_db),
):
    """
    HMAC-signed MP4 streaming endpoint used strictly by Meta's Instagram Reels ingestion servers
    to pull private Google Drive videos securely without exposing OAuth tokens.
    """
    if not MetaService.verify_media_signature(drive_file_id, exp, sig):
        raise HTTPException(
            status_code=403, detail="Invalid or expired Meta media stream signature."
        )

    video_bytes = await _get_normalized_meta_video(drive_file_id, db)
    total_size = len(video_bytes)
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=300",
    }

    range_header = request.headers.get("range")
    if range_header:
        parsed = _parse_byte_range(range_header, total_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_size}", **base_headers},
            )
        start, end = parsed
        chunk = b"" if request.method == "HEAD" else video_bytes[start : end + 1]
        return Response(
            content=chunk,
            status_code=206,
            media_type="video/mp4",
            headers={
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{total_size}",
                "Content-Length": str(end - start + 1),
            },
        )

    return Response(
        content=b"" if request.method == "HEAD" else video_bytes,
        media_type="video/mp4",
        headers={
            **base_headers,
            "Content-Length": str(total_size),
        },
    )


@router.post("/publish-item/{item_id}", dependencies=[Depends(require_admin)])
async def publish_drive_item_to_meta(
    item_id: int,
    payload: Optional[MetaPublishRequest] = Body(default=None),
    db: AsyncSession = Depends(get_db),
):
    """
    Publishes a synced Google Drive video item directly to Instagram Reels and/or Facebook Page
    using real Meta Graph API v21.0 endpoints.
    """
    item = (
        await db.execute(select(YouTubeQueueItem).where(YouTubeQueueItem.id == item_id))
    ).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Queue item not found")

    platforms = payload.platforms if payload else ["instagram", "facebook"]
    try:
        outcome = await MetaService.publish_queue_item(
            db=db,
            item=item,
            platforms=platforms,
            download_bytes_fn=download_drive_video_bytes,
            base_url=settings.BACKEND_PUBLIC_URL or None,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        **outcome,
        "item": YouTubeQueueItemRead.model_validate(item).model_dump(mode="json"),
    }


@router.get("/setup-guide", dependencies=[Depends(require_admin)])
async def get_meta_setup_guide():
    """Returns exact steps to generate a Meta Page Access Token for the linked FB Page + @rais_agencies_frozen_foods IG."""
    return {
        "step_1_app": {
            "title": "Create or Open Meta Business App (developers.facebook.com)",
            "instructions": [
                "Open https://developers.facebook.com/apps and sign in with the Facebook account that manages the RAIS Agencies Facebook Page.",
                "Click Create App -> Other -> Business (or open your existing Business App).",
                "No website privacy audit is needed for personal admin Mode (Development Mode works immediately for pages you own)."
            ],
        },
        "step_2_permissions": {
            "title": "Generate Token in Meta Graph API Explorer",
            "instructions": [
                "Open https://developers.facebook.com/tools/explorer/.",
                "Select your Meta App in the top-right dropdown.",
                "Under 'User or Page', click 'Get Token' -> 'Get Page Access Token'.",
                "Grant these 6 permissions: pages_show_list, pages_read_engagement, pages_manage_posts, pages_manage_engagement (for auto first comments on FB), instagram_basic, instagram_content_publish.",
                "Select your RAIS Agencies Facebook Page (linked to @rais_agencies_frozen_foods Instagram)."
            ],
        },
        "step_3_connect": {
            "title": "Paste Token Here & Auto-Discover Linked IG + FB",
            "instructions": [
                "Copy the generated Access Token from Graph API Explorer.",
                "Tip: Use Meta Access Token Debugger -> 'Extend Access Token' so it stays valid for ~60 days instead of 1 hour.",
                "Paste the token in the 'Connect Meta Account' box — we automatically verify & detect both your Facebook Page and linked Instagram Business Account."
            ],
        },
    }
