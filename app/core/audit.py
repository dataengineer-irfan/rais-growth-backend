import json
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import Column, Integer, String, Text, DateTime
from app.core.database import Base

_audit_actor_ctx: ContextVar[Optional[str]] = ContextVar("rais_audit_actor", default=None)
_audit_ip_ctx: ContextVar[Optional[str]] = ContextVar("rais_audit_ip", default=None)

_GENERIC_ACTORS = {"", "Admin", "Administrator"}


def set_audit_context(
    actor: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> Tuple[Optional[Token], Optional[Token]]:
    t_actor = _audit_actor_ctx.set(actor) if actor is not None else None
    t_ip = _audit_ip_ctx.set(ip_address) if ip_address is not None else None
    return t_actor, t_ip


def reset_audit_context(tokens: Tuple[Optional[Token], Optional[Token]]) -> None:
    t_actor, t_ip = tokens
    if t_actor is not None:
        _audit_actor_ctx.reset(t_actor)
    if t_ip is not None:
        _audit_ip_ctx.reset(t_ip)


def get_audit_actor() -> Optional[str]:
    return _audit_actor_ctx.get()


def get_audit_ip() -> Optional[str]:
    return _audit_ip_ctx.get()


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    action = Column(String(100), nullable=False, index=True)
    actor = Column(String(100), default="SYSTEM", index=True)
    resource_type = Column(String(50), nullable=False, index=True)
    resource_id = Column(String(100), nullable=True)
    details = Column(Text, nullable=True)
    ip_address = Column(String(50), nullable=True)
    timestamp = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


async def log_audit(
    db: AsyncSession,
    action: str,
    resource_type: str,
    resource_id: str = None,
    actor: str = None,
    details: dict = None,
    ip_address: str = None,
):
    """Immutable audit logging capturing authenticated actor and client IP automatically when available."""
    ctx_actor = _audit_actor_ctx.get()
    if actor is None or (actor in _GENERIC_ACTORS and ctx_actor):
        resolved_actor = ctx_actor or actor or "SYSTEM"
    else:
        resolved_actor = actor

    resolved_ip = ip_address or _audit_ip_ctx.get()
    details_str = json.dumps(details) if details else None
    log_entry = AuditLog(
        action=action,
        actor=resolved_actor,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        details=details_str,
        ip_address=resolved_ip,
        timestamp=datetime.now(timezone.utc),
    )
    db.add(log_entry)
    await db.commit()
