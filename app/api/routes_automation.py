from typing import List, Dict, Any, Optional
import json
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.core.database import get_db
from app.core.security import require_admin
from app.core.audit import AuditLog, log_audit
from app.models.entities import (
    AutomationSetting,
    AIGenerationLog,
    IntegrationSyncLog,
    WorkerHeartbeat,
)
from app.schemas.schemas import AutomationSettingRead, AutomationSettingUpdate
from app.services.scheduler_service import scheduler_service

router = APIRouter(
    prefix="/automation",
    tags=["Automation Control Center"],
    dependencies=[Depends(require_admin)],
)

@router.get("/settings", response_model=AutomationSettingRead)
async def get_settings(db: AsyncSession = Depends(get_db)):
    """Fetch automation control settings."""
    stmt = select(AutomationSetting).limit(1)
    res = await db.execute(stmt)
    setting = res.scalar_one_or_none()
    if not setting:
        setting = AutomationSetting()
        db.add(setting)
        await db.commit()
        await db.refresh(setting)
    return setting

@router.put("/settings", response_model=AutomationSettingRead)
async def update_settings(
    data: AutomationSettingUpdate,
    request: Request,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update publishing schedules, safety guardrails, and GA4 property settings with audit logging."""
    stmt = select(AutomationSetting).limit(1)
    res = await db.execute(stmt)
    setting = res.scalar_one_or_none()
    if not setting:
        setting = AutomationSetting()
        db.add(setting)

    updates = data.model_dump(exclude_unset=True)
    for k, v in updates.items():
        setattr(setting, k, v.strip() if isinstance(v, str) else v)
    await db.commit()
    await db.refresh(setting)
    client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else None)
    await log_audit(
        db=db,
        action="AUTOMATION_SETTINGS_UPDATED",
        resource_type="AUTOMATION",
        resource_id=str(setting.id),
        actor=admin_user,
        details=updates,
        ip_address=client_ip,
    )
    return setting

@router.post("/kill-switch")
async def toggle_kill_switch(
    active: bool,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """EMERGENCY PAUSE: Immediately halts all automated & manual publishing."""
    result = await scheduler_service.set_kill_switch(db, active, actor=admin_user)
    return {"emergency_kill_switch": result, "status": "ACTIVE_HALT" if result else "NORMAL"}

@router.get("/audit-logs")
async def get_audit_logs(
    limit: int = 50,
    offset: int = 0,
    action: Optional[str] = None,
    resource_type: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """View immutable audit trail with filtering and pagination."""
    stmt = select(AuditLog)
    if action and action != "ALL":
        stmt = stmt.where(AuditLog.action == action)
    if resource_type and resource_type != "ALL":
        stmt = stmt.where(AuditLog.resource_type == resource_type)
    stmt = stmt.order_by(AuditLog.timestamp.desc()).offset(max(0, offset)).limit(max(1, min(limit, 200)))
    res = await db.execute(stmt)
    logs = res.scalars().all()
    return [
        {
            "id": l.id,
            "action": l.action,
            "actor": l.actor,
            "resource_type": l.resource_type,
            "resource_id": l.resource_id,
            "details": l.details,
            "ip_address": l.ip_address,
            "timestamp": l.timestamp.isoformat(),
        }
        for l in logs
    ]


@router.get("/ai-logs")
async def get_ai_generation_logs(limit: int = 50, task_type: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """View real Gemini vs fallback AI generation telemetry persisted in Postgres."""
    stmt = select(AIGenerationLog)
    if task_type and task_type != "ALL":
        stmt = stmt.where(AIGenerationLog.task_type == task_type)
    stmt = stmt.order_by(desc(AIGenerationLog.created_at)).limit(max(1, min(limit, 200)))
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "task_type": r.task_type,
            "provider": r.provider,
            "model_used": r.model_used,
            "prompt_summary": r.prompt_summary,
            "output_preview": r.output_preview,
            "fallback_used": bool(r.fallback_used),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/integration-logs")
async def get_integration_sync_logs(limit: int = 60, integration_name: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """View historical integration health snapshots logged in Postgres."""
    stmt = select(IntegrationSyncLog)
    if integration_name and integration_name != "ALL":
        stmt = stmt.where(IntegrationSyncLog.integration_name == integration_name)
    stmt = stmt.order_by(desc(IntegrationSyncLog.checked_at)).limit(max(1, min(limit, 200)))
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "integration_name": r.integration_name,
            "status": r.status,
            "last_success_at": r.last_success_at.isoformat() if r.last_success_at else None,
            "last_error": r.last_error,
            "checked_at": r.checked_at.isoformat() if r.checked_at else None,
        }
        for r in rows
    ]


@router.get("/worker-status")
async def get_worker_heartbeat(db: AsyncSession = Depends(get_db)):
    """Returns genuine background Drive watcher and scheduler heartbeat telemetry."""
    rows = (await db.execute(select(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_name))).scalars().all()
    return [
        {
            "worker_name": w.worker_name,
            "status": w.status,
            "last_started_at": w.last_started_at.isoformat() if w.last_started_at else None,
            "last_finished_at": w.last_finished_at.isoformat() if w.last_finished_at else None,
            "last_summary": json.loads(w.last_summary_json) if w.last_summary_json else None,
            "last_error": w.last_error,
            "updated_at": w.updated_at.isoformat() if w.updated_at else None,
        }
        for w in rows
    ]
