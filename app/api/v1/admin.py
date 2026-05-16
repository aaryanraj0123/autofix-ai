"""
AutoFix AI v5.0 — Admin API
Rate limit inspection, API key rotation, system health, org management.
Requires role=admin or role=owner.
"""
from __future__ import annotations
import uuid
from datetime import datetime, timezone
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, func, update, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import generate_api_key
from app.dependencies import get_current_user, CurrentUser, get_redis
from app.models.models import (
    AuditLog, MemoryEntry, Organization, RefreshToken,
    RepairRule, RepairSession, User, WikiPage,
)
from redis.asyncio import Redis

log = structlog.get_logger(__name__)
router = APIRouter()


def _require_admin(current_user: CurrentUser) -> CurrentUser:
    if current_user.role not in ("admin", "owner"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin or owner role required")
    return current_user


# ── System health ──────────────────────────────────────────────────────────────
@router.get("/health/deep")
async def deep_health(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Deep health check: DB, Redis, LLM availability, rule count."""
    _require_admin(current_user)

    checks: dict = {}

    # DB
    try:
        from sqlalchemy import text
        await db.execute(text("SELECT 1"))
        rule_count = await db.scalar(select(func.count(RepairRule.id)))
        memory_count = await db.scalar(select(func.count(MemoryEntry.id)))
        checks["db"] = {"status": "ok", "rules": rule_count, "memory_entries": memory_count}
    except Exception as e:
        checks["db"] = {"status": "error", "error": str(e)}

    # Redis
    try:
        await redis.ping()
        info = await redis.info("server")
        checks["redis"] = {
            "status": "ok",
            "version": info.get("redis_version", "?"),
        }
    except Exception as e:
        checks["redis"] = {"status": "error", "error": str(e)}

    # Local LLM
    if settings.has_local_llm:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=3) as client:
                resp = await client.get(f"{settings.LOCAL_MODEL_URL.rstrip('/v1')}/health")
                checks["local_llm"] = {
                    "status": "ok" if resp.status_code == 200 else "error",
                    "model": settings.LOCAL_MODEL_NAME,
                }
        except Exception as e:
            checks["local_llm"] = {"status": "unavailable", "error": str(e)}

    # Anthropic
    checks["anthropic"] = {
        "status": "configured" if settings.has_anthropic else "not_configured",
        "model": settings.ANTHROPIC_MODEL,
    }

    all_ok = all(v.get("status") in ("ok", "configured", "not_configured")
                 for v in checks.values())

    return {
        "status": "healthy" if all_ok else "degraded",
        "version": settings.VERSION,
        "environment": settings.ENVIRONMENT,
        "checks": checks,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ── API Key management ─────────────────────────────────────────────────────────
@router.post("/api-keys/rotate")
async def rotate_api_key(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Rotate org API key. Old key immediately revoked."""
    _require_admin(current_user)

    new_raw, new_hash = generate_api_key()

    result = await db.execute(
        select(Organization).where(Organization.id == current_user.org_id)
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(404, "Organization not found")

    old_prefix = org.api_key_hash[:8] + "..." if org.api_key_hash else "none"
    org.api_key_hash = new_hash
    await db.commit()

    log.info("api_key_rotated", org_id=str(current_user.org_id), rotated_by=str(current_user.id))

    return {
        "api_key": new_raw,
        "prefix": new_raw[:8] + "...",
        "previous_prefix": old_prefix,
        "warning": "Previous API key immediately revoked. Store new key securely — shown once.",
    }


@router.delete("/api-keys/revoke")
async def revoke_api_key(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Revoke current API key without creating a new one."""
    _require_admin(current_user)
    await db.execute(
        update(Organization)
        .where(Organization.id == current_user.org_id)
        .values(api_key_hash=None)
    )
    await db.commit()
    return {"status": "revoked"}


# ── Session management ────────────────────────────────────────────────────────
@router.delete("/sessions/revoke-all")
async def revoke_all_sessions(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Revoke all refresh tokens for the current user."""
    _require_admin(current_user)
    result = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == current_user.id, RefreshToken.is_revoked == False)
        .values(is_revoked=True)
    )
    await db.commit()
    return {"revoked": result.rowcount}


# ── Organization stats ────────────────────────────────────────────────────────
@router.get("/stats")
async def org_stats(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Organization usage statistics."""
    _require_admin(current_user)

    from datetime import timedelta
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    week_start  = now - timedelta(days=7)

    # Repairs
    total_repairs = await db.scalar(
        select(func.count(RepairSession.id))
        .where(RepairSession.org_id == current_user.org_id)
    )
    this_month = await db.scalar(
        select(func.count(RepairSession.id))
        .where(RepairSession.org_id == current_user.org_id,
               RepairSession.created_at >= month_start)
    )
    fixed_count = await db.scalar(
        select(func.count(RepairSession.id))
        .where(RepairSession.org_id == current_user.org_id,
               RepairSession.status == "fixed")
    )

    # Cost
    total_cost = await db.scalar(
        select(func.sum(RepairSession.llm_cost_usd))
        .where(RepairSession.org_id == current_user.org_id)
    ) or 0.0

    # Layer distribution
    layer_counts_result = await db.execute(
        select(RepairSession.source_layer, func.count(RepairSession.id))
        .where(RepairSession.org_id == current_user.org_id,
               RepairSession.source_layer.isnot(None))
        .group_by(RepairSession.source_layer)
    )
    layer_dist = {row[0]: row[1] for row in layer_counts_result.fetchall()}

    # Top error types
    top_errors_result = await db.execute(
        select(RepairSession.error_type, func.count(RepairSession.id).label("n"))
        .where(RepairSession.org_id == current_user.org_id)
        .group_by(RepairSession.error_type)
        .order_by(func.count(RepairSession.id).desc())
        .limit(10)
    )
    top_errors = [{"error_type": r[0], "count": r[1]} for r in top_errors_result.fetchall()]

    # Users
    user_count = await db.scalar(
        select(func.count(User.id))
        .where(User.org_id == current_user.org_id, User.is_active == True)
    )

    # Org plan
    org_result = await db.execute(
        select(Organization).where(Organization.id == current_user.org_id)
    )
    org = org_result.scalar_one_or_none()

    return {
        "org_id": str(current_user.org_id),
        "plan": org.plan if org else "unknown",
        "repairs": {
            "total": total_repairs or 0,
            "this_month": this_month or 0,
            "fixed": fixed_count or 0,
            "fix_rate": (fixed_count / total_repairs) if total_repairs else 0.0,
            "limit_per_month": org.repairs_per_month if org else 50,
        },
        "cost": {
            "total_usd": float(total_cost),
            "avg_per_repair_usd": float(total_cost) / max(total_repairs or 1, 1),
        },
        "tier_distribution": layer_dist,
        "top_errors": top_errors,
        "users": user_count or 0,
        "timestamp": now.isoformat(),
    }


# ── Rule management ────────────────────────────────────────────────────────────
@router.patch("/rules/{rule_id}/toggle")
async def toggle_rule(
    rule_id: str,
    body: dict,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Enable or disable a repair rule."""
    _require_admin(current_user)
    active = body.get("active", True)
    result = await db.execute(
        update(RepairRule)
        .where(RepairRule.rule_id == rule_id)
        .values(is_active=active)
        .returning(RepairRule.rule_id, RepairRule.name)
    )
    row = result.fetchone()
    if not row:
        raise HTTPException(404, f"Rule {rule_id} not found")
    await db.commit()
    log.info("rule_toggled", rule_id=rule_id, active=active, by=str(current_user.id))
    return {"rule_id": row[0], "name": row[1], "active": active}


# ── Cache management ───────────────────────────────────────────────────────────
@router.delete("/cache/flush")
async def flush_cache(
    redis: Annotated[Redis, Depends(get_redis)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Flush all AutoFix cache entries from Redis (preserves other keys)."""
    _require_admin(current_user)

    deleted = 0
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor, match="fix:*", count=100)
        if keys:
            await redis.delete(*keys)
            deleted += len(keys)
        if cursor == 0:
            break

    log.info("cache_flushed", count=deleted, by=str(current_user.id))
    return {"flushed": deleted}


@router.get("/cache/stats")
async def cache_stats(
    redis: Annotated[Redis, Depends(get_redis)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Redis cache statistics."""
    _require_admin(current_user)

    key_count = 0
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor, match="fix:*", count=100)
        key_count += len(keys)
        if cursor == 0:
            break

    info = await redis.info("stats")
    memory = await redis.info("memory")

    return {
        "fix_keys": key_count,
        "keyspace_hits": info.get("keyspace_hits", 0),
        "keyspace_misses": info.get("keyspace_misses", 0),
        "hit_rate": (
            info.get("keyspace_hits", 0) /
            max(info.get("keyspace_hits", 0) + info.get("keyspace_misses", 0), 1)
        ),
        "used_memory_mb": memory.get("used_memory", 0) / 1024 / 1024,
        "maxmemory_mb": memory.get("maxmemory", 0) / 1024 / 1024,
    }


# ── Memory management ──────────────────────────────────────────────────────────
@router.delete("/memory/{entry_id}")
async def delete_memory_entry(
    entry_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Delete a memory entry (soft delete by setting human_rejected=True)."""
    _require_admin(current_user)

    result = await db.execute(
        update(MemoryEntry)
        .where(MemoryEntry.id == uuid.UUID(entry_id),
               MemoryEntry.org_id == current_user.org_id)
        .values(human_rejected=True)
    )
    if result.rowcount == 0:
        raise HTTPException(404, "Memory entry not found")
    await db.commit()
    return {"status": "rejected", "entry_id": entry_id}


@router.post("/memory/{entry_id}/approve")
async def approve_memory_entry(
    entry_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Human-approve a memory entry (boosts confidence)."""
    _require_admin(current_user)

    result = await db.execute(
        update(MemoryEntry)
        .where(MemoryEntry.id == uuid.UUID(entry_id))
        .values(human_approved=True, human_rejected=False, confidence=0.95)
    )
    if result.rowcount == 0:
        raise HTTPException(404, "Not found")
    await db.commit()
    return {"status": "approved", "entry_id": entry_id, "new_confidence": 0.95}


# ── Audit log ─────────────────────────────────────────────────────────────────
@router.get("/audit")
async def get_audit_log(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    limit: int = 100,
    action: str | None = None,
) -> dict:
    """Retrieve tamper-evident audit log for the organization."""
    _require_admin(current_user)

    q = select(AuditLog).where(
        AuditLog.org_id == current_user.org_id
    ).order_by(AuditLog.created_at.desc()).limit(limit)

    if action:
        q = q.where(AuditLog.action == action)

    result = await db.execute(q)
    entries = result.scalars().all()

    return {
        "entries": [
            {
                "id": str(e.id),
                "action": e.action,
                "user_id": str(e.user_id) if e.user_id else None,
                "resource_type": e.resource_type,
                "resource_id": e.resource_id,
                "extra_data": e.extra_data,
                "ip_address": e.ip_address,
                "entry_hash": e.entry_hash,
                "prev_hash": e.prev_hash,
                "created_at": e.created_at.isoformat(),
            }
            for e in entries
        ],
        "total": len(entries),
    }


# ── Rate limit inspection ─────────────────────────────────────────────────────
@router.get("/rate-limits")
async def get_rate_limits(
    redis: Annotated[Redis, Depends(get_redis)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Inspect current rate limit state for the organization."""
    _require_admin(current_user)

    # Check repair rate limit key
    repair_key = f"ratelimit:repairs:{current_user.org_id}"
    repair_count = await redis.get(repair_key)
    repair_ttl   = await redis.ttl(repair_key)

    return {
        "repairs_per_minute": {
            "limit": settings.RATE_LIMIT_REPAIRS_PER_MINUTE,
            "current": int(repair_count) if repair_count else 0,
            "resets_in_s": max(0, repair_ttl),
        },
        "global_rate_limit": settings.RATE_LIMIT_REPAIRS_PER_MINUTE,
    }
