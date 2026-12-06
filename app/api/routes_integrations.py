import json
from datetime import datetime, timezone
from typing import Any, Dict, List
import httpx
from fastapi import APIRouter, Depends
from sqlalchemy import text, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import AutomationSetting, IntegrationSyncLog, WorkerHeartbeat
from app.services.gbp_service import gbp_service
from app.services.meta_service import MetaService
from app.services.video_ai_service import VideoAIService
from app.services.whatsapp_service import whatsapp_service

router = APIRouter(
    prefix="/integrations",
    tags=["Production Integration Monitoring"],
    dependencies=[Depends(require_admin)],
)


@router.get("/health")
async def get_integrations_health(live_probe: bool = False, db: AsyncSession = Depends(get_db)):
    """
    Verifies actual connectivity/configuration state for all 12 platform integrations.
    Supports live_probe=True to actively ping Meta & Gemini endpoints on demand.
    """
    now = datetime.now(timezone.utc).isoformat()
    checks: List[Dict[str, Any]] = []

    # 1. Neon PostgreSQL / Primary DB
    try:
        await db.execute(text("SELECT 1"))
        checks.append({"name": "Neon PostgreSQL", "status": "CONNECTED", "last_checked_at": now, "detail": "Database query SELECT 1 succeeded."})
    except Exception as exc:
        checks.append({"name": "Neon PostgreSQL", "status": "UNAVAILABLE", "last_checked_at": now, "detail": str(exc)})

    # 2. Backend API
    checks.append({"name": "Backend API (FastAPI)", "status": "CONNECTED", "last_checked_at": now, "detail": f"v{settings.VERSION} responding."})

    # 3. Google Business Profile + Drive + YouTube
    gbp_st = await gbp_service.get_connection_status(db)
    scopes = " ".join(gbp_st.get("scopes_granted") or [])
    if gbp_st.get("is_simulated"):
        checks.append({"name": "Google Business Profile", "status": "DISCONNECTED", "last_checked_at": now, "detail": "USE_MOCK_GBP=True (mock mode active, not live)."})
    elif gbp_st.get("connected"):
        checks.append({"name": "Google Business Profile", "status": "CONNECTED", "last_checked_at": now, "detail": f"Account {gbp_st.get('account_email')} linked."})
    else:
        checks.append({"name": "Google Business Profile", "status": "DISCONNECTED", "last_checked_at": now, "detail": gbp_st.get("message")})

    checks.append({
        "name": "Google Drive",
        "status": "CONNECTED" if (gbp_st.get("connected") and "drive" in scopes) else "PERMISSION_MISSING" if gbp_st.get("connected") else "DISCONNECTED",
        "last_checked_at": now,
        "detail": "Drive readonly scope granted." if "drive" in scopes else "Google OAuth with drive.readonly scope required.",
    })
    checks.append({
        "name": "YouTube Data API",
        "status": "CONNECTED" if (gbp_st.get("connected") and "youtube" in scopes) else "PERMISSION_MISSING" if gbp_st.get("connected") else "DISCONNECTED",
        "last_checked_at": now,
        "detail": "YouTube upload scope granted." if "youtube" in scopes else "Google OAuth with youtube.upload scope required.",
    })

    # 4. Meta Graph API
    meta_st = await MetaService.get_status(db)
    meta_status = "CONNECTED" if meta_st.get("connected") else "DISCONNECTED"
    meta_detail = f"Page {meta_st.get('page_name')} / @{meta_st.get('ig_username')}" if meta_st.get("connected") else meta_st.get("message")
    if live_probe and meta_st.get("connected"):
        try:
            creds = await MetaService.get_credentials(db)
            if creds and creds.get("access_token") and creds.get("page_id"):
                async with httpx.AsyncClient(timeout=8.0) as client:
                    mr = await client.get(
                        f"{MetaService.GRAPH_BASE}/{creds['page_id']}",
                        params={"fields": "id,name", "access_token": creds["access_token"]},
                    )
                if mr.status_code != 200:
                    meta_status = "TOKEN_INVALID"
                    meta_detail = f"Live probe HTTP {mr.status_code}: {mr.text[:140]}"
        except Exception as exc:
            meta_status = "UNAVAILABLE"
            meta_detail = f"Live probe failed: {exc}"
    checks.append({
        "name": "Meta Graph API (IG & FB)",
        "status": meta_status,
        "last_checked_at": now,
        "detail": meta_detail,
    })

    # 5. Gemini AI
    gem_key = await VideoAIService.resolve_gemini_key(db)
    gem_status = "CONNECTED" if gem_key else "DISCONNECTED"
    gem_detail = "Gemini API key configured." if gem_key else "GEMINI_API_KEY not configured; falling back to template engine."
    if live_probe and gem_key:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                gr = await client.get("https://generativelanguage.googleapis.com/v1beta/models", params={"key": gem_key})
            if gr.status_code == 200:
                gem_detail = "Live Gemini API key probe succeeded."
            else:
                gem_status = "AUTH_ERROR" if gr.status_code in (401, 403) else "API_ERROR"
                gem_detail = f"Live Gemini probe HTTP {gr.status_code}"
        except Exception as exc:
            gem_status = "UNAVAILABLE"
            gem_detail = f"Live probe failed: {exc}"
    checks.append({
        "name": "Gemini AI",
        "status": gem_status,
        "last_checked_at": now,
        "detail": gem_detail,
    })

    # 6. WhatsApp Cloud API
    wa_st = await whatsapp_service.get_status(db)
    checks.append({
        "name": "WhatsApp Business Cloud API",
        "status": "CONNECTED" if wa_st.get("connected") else "DISCONNECTED",
        "last_checked_at": now,
        "detail": wa_st.get("message"),
    })

    # 7. Google Places API
    checks.append({
        "name": "Google Places API (New)",
        "status": "CONNECTED" if settings.GOOGLE_PLACES_API_KEY else "DISCONNECTED",
        "last_checked_at": now,
        "detail": "GOOGLE_PLACES_API_KEY configured." if settings.GOOGLE_PLACES_API_KEY else "GOOGLE_PLACES_API_KEY missing.",
    })

    # 8. GA4 & Google Search Console
    auto_setting = (await db.execute(select(AutomationSetting).limit(1))).scalar_one_or_none()
    ga4_prop = ((auto_setting.ga4_property_id if auto_setting else None) or settings.GA4_PROPERTY_ID or "").strip()
    checks.append({
        "name": "Google Analytics 4 (Data API)",
        "status": "CONNECTED" if (ga4_prop and gbp_st.get("connected") and "analytics" in scopes) else ("PERMISSION_MISSING" if ga4_prop and gbp_st.get("connected") else "DISCONNECTED"),
        "last_checked_at": now,
        "detail": f"Property {ga4_prop}" if ga4_prop else "GA4 Property ID not configured; using website analytics tracker.",
    })
    checks.append({
        "name": "Google Search Console",
        "status": "CONNECTED" if ("webmasters" in scopes and gbp_st.get("connected")) else "PERMISSION_MISSING" if gbp_st.get("connected") else "DISCONNECTED",
        "last_checked_at": now,
        "detail": f"Site {settings.GSC_SITE_URL}" if "webmasters" in scopes else "Search Console OAuth scope (webmasters.readonly) not granted.",
    })

    # 9. Background Worker (Real Heartbeat)
    hb = (
        await db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.worker_name == "drive_autopilot"))
    ).scalar_one_or_none()
    if hb:
        w_status = "CONNECTED" if hb.status in ("OK", "IDLE", "RUNNING") else hb.status
        w_detail = (
            f"Last cycle {hb.status} at {hb.last_finished_at.isoformat() if hb.last_finished_at else hb.updated_at.isoformat()}"
            + (f" — Error: {hb.last_error[:120]}" if hb.last_error else "")
        )
    else:
        w_status = "IDLE"
        w_detail = "Background Drive & workflow loop initialized; awaiting first heartbeat execution."
    checks.append({
        "name": "Background Automation Worker",
        "status": w_status,
        "last_checked_at": now,
        "detail": w_detail,
    })

    for c in checks:
        db.add(
            IntegrationSyncLog(
                integration_name=c["name"],
                status=c["status"],
                last_success_at=datetime.now(timezone.utc) if c["status"] == "CONNECTED" else None,
                last_error=None if c["status"] == "CONNECTED" else c["detail"],
                details_json=json.dumps(c),
            )
        )
    await db.commit()

    return {"checked_at": now, "integrations": checks}
