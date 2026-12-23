"""
Database-backed audit logging for security and session events.

Only authorized listeners may read user-level audit history. Global admins
have access to system and cross-user audit data.
"""

import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.postgres_db import postgres_manager
from app.models.audit_models import AuditEvent, AuditUserEvent
from app.security import rbac


def _now() -> int:
    import time
    return int(time.time() * 1000)


class AuditOperation(BaseModel):
    user_id: Optional[str] = None
    event: str
    success: bool = True
    provider: Optional[str] = None
    session_id: Optional[str] = None
    request_id: Optional[str] = None
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    resource_id: Optional[str] = None
    metadata: Dict[str, Any] = {}
    created_at: int = _now()


def create_audit_event(
    user_id: Optional[str],
    event: str,
    success: bool = True,
    provider: Optional[str] = None,
    session_id: Optional[str] = None,
    request_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    resource_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> AuditOperation:
    with postgres_manager.session_scope() as session:
        row = AuditEvent(
            user_id=user_id,
            event=event,
            success=success,
            provider=provider,
            session_id=session_id,
            request_id=request_id,
            ip_address=ip_address,
            user_agent=user_agent,
            resource_id=resource_id,
            metadata=metadata or {},
            created_at=_now(),
        )
        session.add(row)
        session.flush()

    if user_id:
        with postgres_manager.session_scope() as session:
            user_events = AuditUserEvent(
                user_id=user_id,
                event=event,
                success=success,
                session_id=session_id,
                resource_id=resource_id,
                created_at=_now(),
            )
            session.add(user_events)

    return AuditOperation(
        user_id=user_id,
        event=event,
        success=success,
        provider=provider,
        session_id=session_id,
        request_id=request_id,
        ip_address=ip_address,
        user_agent=user_agent,
        resource_id=resource_id,
        metadata=metadata or {},
        created_at=_now(),
    )


def get_user_audit_history(user_id: str, limit: int = 30) -> List[AuditOperation]:
    with postgres_manager.session_scope() as session:
        rows = (
            session.query(AuditUserEvent)
            .filter(AuditUserEvent.user_id == user_id)
            .order_by(AuditUserEvent.created_at.desc())
            .limit(limit)
            .all()
        )
        return [AuditOperation(
            user_id=r.user_id if hasattr(r, "user_id") else user_id,
            event=r.event,
            success=r.success,
            session_id=r.session_id,
            resource_id=r.resource_id,
            created_at=r.created_at,
        ) for r in rows]


def get_admin_audit_history(user_id: str, limit: int = 100) -> List[AuditOperation]:
    with postgres_manager.session_scope() as session:
        rows = (
            session.query(AuditEvent)
            .filter(AuditEvent.user_id != user_id, AuditEvent.user_id.isnot(None))
            .order_by(AuditEvent.created_at.desc())
            .limit(limit)
            .all()
        )
        return [AuditOperation(
            user_id=r.user_id,
            event=r.event,
            success=r.success,
            provider=r.provider,
            session_id=r.session_id,
            request_id=r.request_id,
            ip_address=r.ip_address,
            user_agent=r.user_agent,
            resource_id=r.resource_id,
            metadata=r.metadata,
            created_at=r.created_at,
        ) for r in rows]


audit = create_audit_event
audit_history = AuditOperation
