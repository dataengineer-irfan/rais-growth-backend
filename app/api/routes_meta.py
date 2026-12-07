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
from app.core.audit import log_audit
from app.core.config import settings
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import B2BLead, CustomerEnquiry, MetaWebhookEvent, YouTubeQueueItem
from app.schemas.schemas import (
    MetaConnectRequest,
    MetaPublishRequest,
    MetaStatusResponse,
    YouTubeQueueItemRead,
)
from app.services.meta_service import MetaService
from app.services.scheduler_service import SchedulerService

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
# Kept at max 1 clip (180s TTL) to stay well within Render Free 512MB RAM during concurrent YT/FB uploads.
_MEDIA_STREAM_CACHE: Dict[Tuple[str, int], Tuple[float, bytes]] = {}
_MEDIA_CACHE_TTL_SECONDS = 180


def evict_media_stream_cache(drive_file_id: Optional[str] = None) -> None:
    """Explicitly frees cached normalized MP4 bytes once Meta Reels ingestion completes."""
    if not drive_file_id:
        _MEDIA_STREAM_CACHE.clear()
        return
    for k in [key for key in list(_MEDIA_STREAM_CACHE.keys()) if key[0] == drive_file_id]:
        _MEDIA_STREAM_CACHE.pop(k, None)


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


@router.post("/publish-item/{item_id}")
async def publish_drive_item_to_meta(
    item_id: int,
    payload: Optional[MetaPublishRequest] = Body(default=None),
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Publishes a synced Google Drive video item directly to Instagram Reels and/or Facebook Page
    using real Meta Graph API v21.0 endpoints.
    """
    await SchedulerService().ensure_publishing_allowed(
        db, action_label="Meta IG/FB video publish", actor=admin_user, resource_type="YOUTUBE_QUEUE", resource_id=str(item_id)
    )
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


@router.get("/webhook")
async def verify_meta_webhook(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
    db: AsyncSession = Depends(get_db),
):
    """Verifies Meta Graph Webhooks for Instagram Comments & Messenger DMs."""
    from app.services.whatsapp_service import whatsapp_service
    creds = await whatsapp_service.get_credentials(db)
    allowed_tokens = {creds.get("verify_token") or "", "rais-meta-verify-2026", "rais-wa-verify-2026"}
    if hub_mode == "subscribe" and hub_verify_token in allowed_tokens and hub_challenge is not None:
        return Response(content=hub_challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Meta webhook verification failed")


@router.post("/webhook")
async def receive_meta_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """
    Live Instagram Comments ('RATES', 'PRICE', 'CATALOG') & DM Webhook Handler.
    Logs every inbound social intent to MetaWebhookEvent + B2BLead + CustomerEnquiry without inventing prices.
    """
    from sqlalchemy import desc
    from app.services.whatsapp_service import whatsapp_service
    from app.services.automation_engine import automation_engine

    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256")
    if not whatsapp_service.verify_webhook_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256 webhook signature")

    payload = await request.json()
    processed = 0
    creds = await MetaService.get_credentials(db)
    is_halted = await SchedulerService().check_kill_switch(db)
    catalog_url = "https://dataengineer-irfan.github.io/RAIS-AGENCIES/#/products"
    safe_reply = (
        f"Namaste! Thank you for contacting RAIS Agencies Rayachoty. "
        f"Browse all 100 commercial SKUs at {catalog_url} or WhatsApp 9347453135 for today's wholesale trade rates."
    )

    for entry in payload.get("entry") or []:
        # 1. Instagram Comment Events
        for chg in entry.get("changes") or []:
            if chg.get("field") != "comments":
                continue
            val = chg.get("value") or {}
            ext_id = str(val.get("id") or "")
            msg_text = str(val.get("text") or "").strip()
            if not ext_id or not msg_text:
                continue
            if (await db.execute(select(MetaWebhookEvent).where(MetaWebhookEvent.external_event_id == ext_id))).scalar_one_or_none():
                continue

            sender_obj = val.get("from") or {}
            username = str(sender_obj.get("username") or "instagram_user")
            media_id = str((val.get("media") or {}).get("id") or "")
            upper = msg_text.upper()
            is_intent = any(k in upper for k in ("RATE", "PRICE", "CATALOG", "LIST", "MENU", "MOZZ", "FRIES", "MOMOS", "BOX"))

            lead = B2BLead(
                business_name=f"@{username}",
                contact_person=username,
                phone="SOCIAL_DM_PENDING",
                business_type="Cafe / Social Inquiry",
                location="Rayachoty",
                product_interest=msg_text[:200],
                lead_source="Instagram Reel Comment",
            )
            db.add(lead)
            await db.flush()

            enq = CustomerEnquiry(
                lead_id=lead.id,
                channel="SOCIAL",
                customer_name=f"@{username}",
                phone="SOCIAL_DM_PENDING",
                product_name="IG Reel Comment Inquiry",
                quantity_text=msg_text[:120],
                notes=f"IG Media ID: {media_id or 'N/A'}",
                status="NEW",
            )
            db.add(enq)
            await db.flush()

            reply_sent = False
            reply_error = None
            if is_intent and not is_halted and creds and creds.get("access_token") and creds.get("ig_user_id"):
                try:
                    async with httpx.AsyncClient(timeout=12.0) as client:
                        resp = await client.post(
                            f"{MetaService.GRAPH_BASE}/{creds['ig_user_id']}/messages",
                            params={"access_token": creds["access_token"]},
                            json={"recipient": {"comment_id": ext_id}, "message": {"text": safe_reply}},
                        )
                    if resp.status_code in (200, 201):
                        reply_sent = True
                    else:
                        reply_error = f"Meta Graph {resp.status_code}: {resp.text[:180]}"
                except Exception as exc:
                    reply_error = str(exc)
            elif is_halted:
                reply_error = "Kill Switch active — private auto-reply skipped."
                await SchedulerService().log_blocked_cycle(
                    db,
                    action_label="Meta webhook private auto-reply",
                    resource_type="META_WEBHOOK",
                    resource_id=str(external_event_id),
                    actor="meta-webhook",
                )
            elif not (creds and creds.get("access_token")):
                reply_error = "Meta Page Access Token not connected; queued for manual DM reply."

            ev = MetaWebhookEvent(
                external_event_id=ext_id,
                platform="instagram",
                event_type="comment",
                sender_id=str(sender_obj.get("id") or ""),
                sender_username=username,
                media_id=media_id or None,
                message_text=msg_text,
                reply_sent=reply_sent,
                reply_text=safe_reply if reply_sent else None,
                reply_error=reply_error,
                lead_id=lead.id,
                enquiry_id=enq.id,
            )
            db.add(ev)
            await db.commit()
            await automation_engine.trigger_event(
                db=db,
                trigger_type="new_enquiry",
                payload={"enquiry_id": enq.id, "lead_id": lead.id, "customer_name": f"@{username}", "product_name": msg_text[:100]},
                idempotency_key=f"meta-ig-comment-{ext_id}",
            )
            processed += 1

        # 2. Direct Messages (IG / Messenger)
        for msg_ev in entry.get("messaging") or []:
            msg_obj = msg_ev.get("message") or {}
            ext_id = str(msg_obj.get("mid") or "")
            msg_text = str(msg_obj.get("text") or "").strip()
            if not ext_id or not msg_text or msg_obj.get("is_echo"):
                continue
            if (await db.execute(select(MetaWebhookEvent).where(MetaWebhookEvent.external_event_id == ext_id))).scalar_one_or_none():
                continue
            sender_id = str((msg_ev.get("sender") or {}).get("id") or "unknown")
            lead = B2BLead(
                business_name=f"Meta DM ({sender_id[-6:]})",
                contact_person=sender_id,
                phone="SOCIAL_DM_PENDING",
                business_type="Social Buyer",
                location="Rayachoty",
                product_interest=msg_text[:200],
                lead_source="Meta Direct Message",
            )
            db.add(lead)
            await db.flush()
            ev = MetaWebhookEvent(
                external_event_id=ext_id,
                platform="instagram",
                event_type="dm",
                sender_id=sender_id,
                sender_username=sender_id,
                message_text=msg_text,
                reply_sent=False,
                reply_error="Logged to Inbox; reply via Desk." if not is_halted else "Kill Switch active.",
                lead_id=lead.id,
            )
            db.add(ev)
            await db.commit()
            processed += 1

    return {"status": "OK", "processed": processed}


@router.get("/webhook-events", dependencies=[Depends(require_admin)])
async def list_meta_webhook_events(limit: int = 50, db: AsyncSession = Depends(get_db)):
    """Returns captured Instagram Comments & Messenger DM webhook events."""
    from sqlalchemy import desc
    rows = (await db.execute(select(MetaWebhookEvent).order_by(desc(MetaWebhookEvent.created_at)).limit(limit))).scalars().all()
    return [
        {
            "id": e.id,
            "external_event_id": e.external_event_id,
            "platform": e.platform,
            "event_type": e.event_type,
            "sender_id": e.sender_id,
            "sender_username": e.sender_username,
            "media_id": e.media_id,
            "message_text": e.message_text,
            "reply_sent": bool(e.reply_sent),
            "reply_text": e.reply_text,
            "reply_error": e.reply_error,
            "lead_id": e.lead_id,
            "enquiry_id": e.enquiry_id,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in rows
    ]


@router.post("/webhook-events/{event_id}/reply")
async def reply_meta_webhook_event(
    event_id: int,
    payload: dict = Body(...),
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Dispatches a reply to a captured Instagram Comment / DM via Meta Graph API (respects Kill Switch)."""
    await SchedulerService().ensure_publishing_allowed(
        db, action_label="Meta Social Inbox reply", actor=admin_user, resource_type="META_WEBHOOK", resource_id=str(event_id)
    )
    ev = (await db.execute(select(MetaWebhookEvent).where(MetaWebhookEvent.id == event_id))).scalar_one_or_none()
    if not ev:
        raise HTTPException(status_code=404, detail="Webhook event not found")
    reply_text = str(payload.get("reply_text") or "").strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply text is required")
    creds = await MetaService.get_credentials(db)
    if not creds or not creds.get("access_token") or not creds.get("ig_user_id"):
        raise HTTPException(status_code=400, detail="Meta Page Access Token & IG Business Account must be connected first.")

    target_body = (
        {"recipient": {"comment_id": ev.external_event_id}, "message": {"text": reply_text}}
        if ev.event_type == "comment"
        else {"recipient": {"id": ev.sender_id}, "message": {"text": reply_text}}
    )
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.post(
            f"{MetaService.GRAPH_BASE}/{creds['ig_user_id']}/messages",
            params={"access_token": creds["access_token"]},
            json=target_body,
        )
    if resp.status_code not in (200, 201):
        ev.reply_error = f"Meta Graph {resp.status_code}: {resp.text[:180]}"
        await db.commit()
        raise HTTPException(status_code=400, detail=ev.reply_error)
    ev.reply_sent = True
    ev.reply_text = reply_text
    ev.reply_error = None
    await db.commit()
    await log_audit(db=db, action="META_INBOX_REPLIED", resource_type="META_WEBHOOK", resource_id=str(ev.id), actor=admin_user)
    return {"status": "SENT", "id": ev.id, "reply_text": reply_text}
