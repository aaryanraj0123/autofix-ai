"""
AutoFix AI v5.0 — Repairs API

FIX: UUID crash — uuid.UUID(session_id) with no try/except returned 500 for invalid UUIDs
FIX: Feedback endpoint had no rate limiting
FIX: Feedback endpoint created a new Redis connection per request (leak)
FIX: DB session used inside SSE generator after potential timeout — added guard
FIX: Billing fail-open — now respects BILLING_FAIL_CLOSED setting
"""
from __future__ import annotations
import asyncio
import json
import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.dependencies import get_current_user, get_repair_orchestrator, get_redis, CurrentUser
from app.models.models import RepairSession, RepairEvent, AuditLog
from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest

log = structlog.get_logger(__name__)
router = APIRouter()
limiter = Limiter(key_func=get_remote_address)


# ── Schemas ───────────────────────────────────────────────────────────────────
class CreateRepairRequest(BaseModel):
    traceback: str = Field(..., min_length=10, max_length=50_000,
                           description="Raw Python traceback text")
    repo_path: str | None = Field(None, description="Absolute path to repo on server")
    repo_url: str | None = Field(None, description="Git clone URL")
    commit_sha: str | None = None
    branch: str | None = None
    validation_level: str = Field("basic", pattern="^(basic|imports|tests)$")
    allow_auto_apply: bool = True
    github_repo: str | None = None
    github_pr_number: int | None = None
    github_run_id: str | None = None


# ── Helpers ───────────────────────────────────────────────────────────────────
def _parse_session_uuid(session_id: str) -> uuid.UUID:
    """FIX: centralized UUID parsing with a 400 response on bad input."""
    try:
        return uuid.UUID(session_id)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail=f"Invalid session_id: {session_id!r}")


# ── Endpoints ─────────────────────────────────────────────────────────────────
@router.post("")
@limiter.limit(f"{settings.RATE_LIMIT_REPAIRS_PER_MINUTE}/minute")
async def create_repair(
    request: Request,
    body: CreateRepairRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    orchestrator: Annotated[RepairOrchestrator, Depends(get_repair_orchestrator)],
) -> StreamingResponse:
    """
    Submit a repair request. Returns an SSE stream of repair events.
    Events: REPAIR_STARTED → FINGERPRINT_COMPUTED → [layer events] → REPAIR_COMPLETE
    """
    session_id = str(uuid.uuid4())

    # Audit BEFORE execute
    audit = AuditLog(
        org_id=current_user.org_id,
        user_id=current_user.id,
        session_id=uuid.UUID(session_id),
        action="REPAIR_REQUESTED",
        resource_type="repair_session",
        resource_id=session_id,
        extra_data={
            "validation_level": body.validation_level,
            "has_repo": bool(body.repo_path),
            "github_repo": body.github_repo,
        },
        ip_address=request.client.host if request.client else None,
    )
    db.add(audit)
    await db.commit()

    # Billing enforcement — check plan limit before starting
    from app.services.billing_engine import UsageMeter, BillingEnforcer, PLANS
    from app.models.models import Organization
    from sqlalchemy import select as _select
    from redis.asyncio import Redis

    try:
        _redis: Redis = await get_redis()
        _meter = UsageMeter(_redis)
        _org_result = await db.execute(
            _select(Organization).where(Organization.id == current_user.org_id)
        )
        _org = _org_result.scalar_one_or_none()
        if _org:
            _plan = _org.plan or "free"
            _limit = PLANS.get(_plan, PLANS["free"])["repairs_per_month"]
            _enforcer = BillingEnforcer(_meter)
            await _enforcer.check_and_increment(
                str(current_user.org_id), _plan,
                _org.created_at, _limit,
            )
    except Exception as _billing_err:
        # FIX: In production, billing check failure is fatal (fail-closed).
        # In dev/test, log and continue (fail-open).
        if settings.BILLING_FAIL_CLOSED and settings.is_production:
            log.error("billing_check_failed_closing", error=str(_billing_err))
            raise HTTPException(
                status_code=503,
                detail="Billing service unavailable. Please try again shortly.",
            )
        log.warning("billing_check_failed_open", error=str(_billing_err))

    _github_token = request.headers.get("X-GitHub-Token", "")
    _org_auto_apply = request.headers.get("X-Org-Auto-Apply", "").lower() == "true"

    repair_request = RepairRequest(
        traceback_text=body.traceback,
        repo_path=body.repo_path,
        repo_url=body.repo_url,
        commit_sha=body.commit_sha,
        branch=body.branch,
        org_id=str(current_user.org_id),
        user_id=str(current_user.id),
        github_repo=body.github_repo,
        github_pr_number=body.github_pr_number,
        github_run_id=body.github_run_id,
        github_token=_github_token,
        validation_level=body.validation_level,
        allow_auto_apply=body.allow_auto_apply,
        org_auto_apply_enabled=_org_auto_apply,
    )

    async def event_stream():
        try:
            async for event in orchestrator.repair(repair_request, session_id):
                yield event.to_sse()
                await asyncio.sleep(0)  # yield to event loop

                if event.event_type == "REPAIR_COMPLETE":
                    # FIX: Use a fresh DB session for the terminal persist —
                    # the request-scoped `db` session may have timed out during
                    # a long-running repair stream.
                    from app.core.database import AsyncSessionFactory
                    async with AsyncSessionFactory() as persist_db:
                        await _persist_terminal_event(
                            persist_db, session_id, current_user, event, body
                        )

        except asyncio.CancelledError:
            log.info("repair_stream_cancelled", session_id=session_id)
        except Exception as e:
            log.error("repair_stream_error", session_id=session_id, error=str(e))
            error_event = f"event: ERROR\ndata: {json.dumps({'error': str(e)})}\n\n"
            yield error_event

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Session-ID": session_id,
        },
    )


@router.get("")
async def list_repairs(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
) -> dict:
    """List repair sessions for the current organization."""
    q = select(RepairSession).where(
        RepairSession.org_id == current_user.org_id
    ).order_by(RepairSession.created_at.desc()).limit(limit).offset(offset)

    # FIX: validate status against allowed values to prevent unexpected query behavior
    _VALID_STATUSES = {"fixed", "failed", "pending", "out_of_scope", "loop_detected", "timed_out"}
    if status:
        if status not in _VALID_STATUSES:
            raise HTTPException(400, f"Invalid status. Allowed: {sorted(_VALID_STATUSES)}")
        q = q.where(RepairSession.status == status)

    result = await db.execute(q)
    sessions = result.scalars().all()

    return {
        "items": [
            {
                "id": str(s.id),
                "status": s.status,
                "error_type": s.error_type,
                "source_layer": s.source_layer,
                "confidence": float(s.confidence) if s.confidence else None,
                "llm_cost_usd": float(s.llm_cost_usd),
                "total_elapsed_ms": s.total_elapsed_ms,
                "created_at": s.created_at.isoformat(),
            }
            for s in sessions
        ],
        "total": len(sessions),
        "limit": limit,
        "offset": offset,
    }


@router.get("/{session_id}")
async def get_repair(
    session_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Get full repair session with events and explainability."""
    # FIX: parse UUID first — returns 400 (not 500) on invalid format
    session_uuid = _parse_session_uuid(session_id)

    result = await db.execute(
        select(RepairSession).where(
            RepairSession.id == session_uuid,
            RepairSession.org_id == current_user.org_id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Repair session not found")

    events_result = await db.execute(
        select(RepairEvent).where(RepairEvent.session_id == session.id)
        .order_by(RepairEvent.created_at.asc())
    )
    events = events_result.scalars().all()

    return {
        "id": str(session.id),
        "status": session.status,
        "fingerprint": session.fingerprint,
        "error_type": session.error_type,
        "error_message": session.error_message,
        "source_layer": session.source_layer,
        "final_patch": session.final_patch,
        "confidence": float(session.confidence) if session.confidence else None,
        "iterations": session.iterations,
        "llm_cost_usd": float(session.llm_cost_usd),
        "total_elapsed_ms": session.total_elapsed_ms,
        "explainability": session.explainability,
        "validation_result": session.validation_result,
        "wiki_pages_used": session.wiki_pages_used,
        "events": [
            {"type": e.event_type, "payload": e.payload, "at": e.created_at.isoformat()}
            for e in events
        ],
        "created_at": session.created_at.isoformat(),
        "completed_at": session.completed_at.isoformat() if session.completed_at else None,
    }


@router.post("/{session_id}/feedback")
@limiter.limit(f"{settings.RATE_LIMIT_FEEDBACK_PER_MINUTE}/minute")  # FIX: was missing
async def submit_feedback(
    request: Request,  # FIX: required for @limiter.limit
    session_id: str,
    body: dict,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    # FIX: inject shared Redis pool instead of creating new connection per request
    redis=Depends(get_redis),
) -> dict:
    """Submit feedback (accepted/rejected) for a repair — improves confidence scores."""
    from app.services.cache_service import CacheService
    from app.services.memory_service import MemoryService

    # FIX: parse UUID first
    session_uuid = _parse_session_uuid(session_id)

    result = await db.execute(
        select(RepairSession).where(
            RepairSession.id == session_uuid,
            RepairSession.org_id == current_user.org_id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Not found")

    accepted: bool = body.get("accepted", True)

    # FIX: use injected Redis pool (no new connection per request)
    cache_svc = CacheService(redis)
    await cache_svc.update_confidence(session.fingerprint, success=accepted)

    mem_svc = MemoryService()
    await mem_svc.update_outcome(session.fingerprint, accepted, str(current_user.org_id))

    return {"accepted": accepted, "session_id": session_id}


# ── Internal helpers ──────────────────────────────────────────────────────────
async def _persist_terminal_event(
    db: AsyncSession,
    session_id: str,
    current_user: CurrentUser,
    event,
    body: CreateRepairRequest,
) -> None:
    """Persist repair session to database from REPAIR_COMPLETE event."""
    from datetime import datetime, timezone
    from app.services.fingerprinting import fingerprint_from_traceback

    payload = event.payload
    try:
        fp, parsed = fingerprint_from_traceback(body.traceback)
    except Exception:
        fp = "unknown"
        parsed = None

    session = RepairSession(
        id=uuid.UUID(session_id),
        org_id=current_user.org_id,
        user_id=current_user.id,
        fingerprint=fp,
        error_type=parsed.error_type if parsed else "unknown",
        error_message=parsed.error_value[:500] if parsed else body.traceback[:500],
        traceback_raw=body.traceback,
        traceback_normalized=body.traceback[:1000],
        repo_path=body.repo_path,
        repo_url=body.repo_url,
        commit_sha=body.commit_sha,
        branch=body.branch,
        status=payload.get("status", "failed"),
        source_layer=payload.get("source_layer"),
        final_patch=payload.get("patch"),
        confidence=payload.get("confidence"),
        iterations=payload.get("iterations", 0),
        llm_cost_usd=payload.get("llm_cost_usd", 0.0),
        total_elapsed_ms=payload.get("total_elapsed_ms"),
        github_repo=body.github_repo,
        github_pr_number=body.github_pr_number,
        github_run_id=body.github_run_id,
        explainability={"explanation": payload.get("explanation", "")},
        validation_result=payload.get("validation", {}),
        completed_at=datetime.now(timezone.utc),
    )

    try:
        db.add(session)
        await db.commit()
    except Exception as e:
        log.error("session_persist_failed", error=str(e))
        await db.rollback()
