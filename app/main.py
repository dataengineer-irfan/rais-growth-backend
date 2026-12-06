import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.core.database import AsyncSessionLocal

from app.api.routes_business_info import router as business_info_router
from app.api.routes_campaigns import router as campaigns_router
from app.api.routes_reviews import router as reviews_router
from app.api.routes_google import router as google_router
from app.api.routes_seo import router as seo_router
from app.api.routes_leads import router as leads_router
from app.api.routes_automation import router as automation_router
from app.api.routes_youtube import router as youtube_router, _run_autopilot_locked
from app.api.routes_meta import router as meta_router
from app.api.routes_auth import router as auth_router
from app.api.routes_media import router as media_router
from app.api.routes_analytics import router as analytics_router
from app.api.routes_workflows import router as workflows_router
from app.api.routes_reels import router as reels_router
from app.api.routes_whatsapp import router as whatsapp_router
from app.api.routes_discovery import router as discovery_router
from app.api.routes_crm import router as crm_router
from app.api.routes_ai import router as ai_router
from app.api.routes_integrations import router as integrations_router


def _is_ist_active_hours(now_utc=None) -> bool:
    """Returns True during 07:00–22:59 IST so background Drive polling lets Neon sleep 8h overnight."""
    from datetime import datetime, timedelta, timezone

    utc_dt = now_utc or datetime.now(timezone.utc)
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    ist_hour = (utc_dt + timedelta(hours=5, minutes=30)).hour
    return 7 <= ist_hour < 23


async def _record_worker_heartbeat(
    session,
    status: str,
    started_at=None,
    finished_at=None,
    summary=None,
    error: str = None,
):
    import json
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.models.entities import WorkerHeartbeat

    hb = (
        await session.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.worker_name == "drive_autopilot"))
    ).scalar_one_or_none()
    if not hb:
        hb = WorkerHeartbeat(worker_name="drive_autopilot")
        session.add(hb)
    hb.status = status
    if started_at is not None:
        hb.last_started_at = started_at
    if finished_at is not None:
        hb.last_finished_at = finished_at
    if summary is not None:
        hb.last_summary_json = json.dumps(summary)[:4000]
    hb.last_error = error[:1000] if error else None
    hb.updated_at = datetime.now(timezone.utc)
    await session.commit()


async def _drive_autopilot_loop():
    """Hands-free watcher: scans Drive 15s after cold boot, then every 15m during 7AM-11PM IST (lets Neon sleep overnight even when Render runs 24/7)."""
    import logging
    from datetime import datetime, timezone
    from app.core.database import wait_for_db_ready
    from app.services.automation_engine import automation_engine

    logger = logging.getLogger("rais.autopilot")
    first_cycle = True
    while True:
        try:
            await wait_for_db_ready()
            await asyncio.sleep(15 if first_cycle else 900)
            was_first = first_cycle
            first_cycle = False
            if not was_first and not _is_ist_active_hours():
                async with AsyncSessionLocal() as session:
                    await _record_worker_heartbeat(session, status="IDLE", summary={"reason": "overnight_ist_quiet_hours"})
                continue
            started = datetime.now(timezone.utc)
            async with AsyncSessionLocal() as session:
                await _record_worker_heartbeat(session, status="RUNNING", started_at=started)
                res = await _run_autopilot_locked(session)
                due_runs = await automation_engine.run_due_scheduled_workflows(session)
                fin_status = "HALTED" if (res or {}).get("status") == "HALTED" else "OK"
                await _record_worker_heartbeat(
                    session,
                    status=fin_status,
                    finished_at=datetime.now(timezone.utc),
                    summary={
                        "autopilot_status": (res or {}).get("status"),
                        "new_videos": (res or {}).get("new_videos_found", 0),
                        "scheduled_workflows_run": len(due_runs or []),
                    },
                )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            first_cycle = False
            logger.exception("[Auto-Pilot] Background Drive/workflow cycle failed")
            try:
                async with AsyncSessionLocal() as err_session:
                    await _record_worker_heartbeat(
                        err_session,
                        status="ERROR",
                        finished_at=datetime.now(timezone.utc),
                        error=str(exc),
                    )
            except Exception:
                pass


def _ensure_rais_logging() -> None:
    import logging
    import sys

    rais_logger = logging.getLogger("rais")
    if not rais_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
        rais_logger.addHandler(handler)
    rais_logger.setLevel(logging.INFO)
    rais_logger.propagate = False


async def _bootstrap_db_and_workflows():
    """Run DB init/seed/recovery with retries in background so $PORT binds immediately on Render cold boot."""
    import logging
    import time
    from app.core.database import finish_db_bootstrap, init_db
    from app.seed_data.seed import seed_initial_data
    from app.services.automation_engine import automation_engine

    logger = logging.getLogger("rais.startup")
    t0 = time.monotonic()
    try:
        for attempt in range(1, 4):
            try:
                await init_db()
                async with AsyncSessionLocal() as session:
                    await seed_initial_data(session)
                    await automation_engine.ensure_default_workflows(session)
                    await automation_engine.recover_stale_executions(session)
                logger.info(
                    "Background DB bootstrap complete in %.2fs (attempt %d)",
                    time.monotonic() - t0,
                    attempt,
                )
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background DB bootstrap failed (attempt %d/3)", attempt)
                if attempt < 3:
                    await asyncio.sleep(attempt * 2.5)
    finally:
        finish_db_bootstrap()


async def _run_due_workflows_after_boot():
    """Run due scheduled workflows only after DB bootstrap finishes and Uvicorn is serving HTTP."""
    import logging
    from app.core.database import wait_for_db_ready
    from app.services.automation_engine import automation_engine

    logger = logging.getLogger("rais.startup")
    try:
        await wait_for_db_ready()
        await asyncio.sleep(5)
        async with AsyncSessionLocal() as session:
            await automation_engine.run_due_scheduled_workflows(session)
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Post-boot workflow run failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core.database import begin_db_bootstrap

    _ensure_rais_logging()
    begin_db_bootstrap()
    bootstrap_task = asyncio.create_task(_bootstrap_db_and_workflows())
    startup_wf_task = asyncio.create_task(_run_due_workflows_after_boot())
    autopilot_task = asyncio.create_task(_drive_autopilot_loop())
    try:
        yield
    finally:
        # Shutdown: Cancel background tasks cleanly
        for task in (autopilot_task, startup_wf_task, bootstrap_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="AI-Powered Google Business Profile Automation Platform for RAIS Agencies, Rayachoty.",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def audit_context_middleware(request, call_next):
    from app.core.audit import reset_audit_context, set_audit_context

    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    client_ip = forwarded or (request.client.host if request.client else None)
    tokens = set_audit_context(actor=None, ip_address=client_ip)
    try:
        return await call_next(request)
    finally:
        reset_audit_context(tokens)

import os
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

# API Routers
app.include_router(auth_router, prefix=settings.API_V1_STR)
app.include_router(business_info_router, prefix=settings.API_V1_STR)
app.include_router(campaigns_router, prefix=settings.API_V1_STR)
app.include_router(reviews_router, prefix=settings.API_V1_STR)
app.include_router(google_router, prefix=settings.API_V1_STR)
app.include_router(seo_router, prefix=settings.API_V1_STR)
app.include_router(leads_router, prefix=settings.API_V1_STR)
app.include_router(automation_router, prefix=settings.API_V1_STR)
app.include_router(youtube_router, prefix=settings.API_V1_STR)
app.include_router(meta_router, prefix=settings.API_V1_STR)
app.include_router(media_router, prefix=settings.API_V1_STR)
app.include_router(analytics_router, prefix=settings.API_V1_STR)
app.include_router(workflows_router, prefix=settings.API_V1_STR)
app.include_router(reels_router, prefix=settings.API_V1_STR)
app.include_router(whatsapp_router, prefix=settings.API_V1_STR)
app.include_router(discovery_router, prefix=settings.API_V1_STR)
app.include_router(crm_router, prefix=settings.API_V1_STR)
app.include_router(ai_router, prefix=settings.API_V1_STR)
app.include_router(integrations_router, prefix=settings.API_V1_STR)

@app.api_route("/api/health", methods=["GET", "HEAD"], tags=["Health"])
async def health_check():
    return {
        "status": "HEALTHY",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "mode": "DEVELOPMENT_MOCK_GBP" if settings.USE_MOCK_GBP else "PRODUCTION_LIVE_GBP",
        "verified_location": "Rayachoty, Annamayya District, AP"
    }

# Static Frontend SPA Serving (Render Production Client Access)
static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
if os.path.exists(static_dir):
    assets_dir = os.path.join(static_dir, "assets")
    if os.path.exists(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/", tags=["Dashboard SPA"], include_in_schema=False)
    async def serve_dashboard_root():
        index_file = os.path.join(static_dir, "index.html")
        if os.path.exists(index_file):
            return FileResponse(index_file)
        return {
            "service": settings.PROJECT_NAME,
            "version": settings.VERSION,
            "status": "ONLINE"
        }

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_dashboard_spa(full_path: str):
        if full_path.startswith("api") or full_path.startswith("docs") or full_path.startswith("openapi.json"):
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Not Found")
        file_path = os.path.join(static_dir, full_path)
        if os.path.isfile(file_path):
            return FileResponse(file_path)
        index_file = os.path.join(static_dir, "index.html")
        if os.path.exists(index_file):
            return FileResponse(index_file)
else:
    @app.get("/", tags=["Root"])
    async def root():
        return {
            "service": settings.PROJECT_NAME,
            "version": settings.VERSION,
            "status": "ONLINE",
            "docs_url": "/docs",
            "health_check": "/api/health",
            "google_status": f"{settings.API_V1_STR}/google/status",
            "verified_location": "Rayachoty, Annamayya District, Andhra Pradesh"
        }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
