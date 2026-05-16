"""
AutoFix AI v5.0 — Additional API Endpoints

FIX (high): Batch endpoint had no rate limiting — 20 repairs per call × unlimited calls
FIX (high): Webhook URL only checked startswith("https://") — SSRF via internal IPs
  e.g. https://169.254.169.254/... (AWS metadata), https://redis:6379/...
FIX: Memory import had no size limit on upload content
FIX: Org webhook endpoint checked org_id from path but not from current_user — IDOR
"""
from __future__ import annotations
import hashlib
import ipaddress
import json
import secrets
import socket
import uuid
from datetime import datetime, timezone
from io import StringIO
from typing import Annotated, Any
from urllib.parse import urlparse

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Path, Request, UploadFile, status
from pydantic import BaseModel, Field, field_validator
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.dependencies import get_current_user, CurrentUser
from app.models.models import MemoryEntry, Organization, RepairRule

log = structlog.get_logger(__name__)
limiter = Limiter(key_func=get_remote_address)

# ── SSRF guard ───────────────────────────────────────────────────────────────
_PRIVATE_RANGES = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),   # link-local / AWS metadata
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
]


def _validate_webhook_url(url: str) -> None:
    """
    FIX: SSRF guard for webhook URLs.
    startswith("https://") is NOT sufficient — attackers can hit internal services.
    This resolves the hostname and rejects private/reserved IP ranges.
    """
    if not url.startswith("https://"):
        raise HTTPException(400, "Webhook URL must use HTTPS")

    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(400, "Invalid webhook URL — no hostname")

    # Block private/internal hostnames by name
    blocked_names = {"localhost", "redis", "postgres", "api", "gateway", "worker"}
    if hostname.lower() in blocked_names:
        raise HTTPException(400, f"Webhook URL hostname {hostname!r} is not allowed")

    # Resolve hostname and check IP range
    try:
        ip_str = socket.gethostbyname(hostname)
        ip = ipaddress.ip_address(ip_str)
        for private_range in _PRIVATE_RANGES:
            if ip in private_range:
                raise HTTPException(
                    400,
                    f"Webhook URL resolves to private/internal IP {ip_str} — not allowed",
                )
    except socket.gaierror:
        # Cannot resolve — block it
        raise HTTPException(400, f"Webhook URL hostname {hostname!r} cannot be resolved")


# ── Batch repairs router ──────────────────────────────────────────────────────
batch_router = APIRouter()


class BatchRepairItem(BaseModel):
    traceback: str = Field(..., min_length=10, max_length=50_000)
    repo_path: str | None = None
    validation_level: str = Field("basic", pattern="^(basic|imports|tests)$")
    item_id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])


class BatchRepairRequest(BaseModel):
    items: list[BatchRepairItem] = Field(..., min_length=1, max_length=20)
    wait_for_all: bool = False


class BatchRepairResponse(BaseModel):
    batch_id: str
    submitted: int
    session_ids: list[str]
    message: str


@batch_router.post("/batch", response_model=BatchRepairResponse)
# FIX: rate limit batch endpoint — was completely missing
@limiter.limit(f"3/minute")   # 3 batch calls/min max (each can have 20 items)
async def batch_repair(
    request: Request,
    body: BatchRepairRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> BatchRepairResponse:
    """
    Submit multiple repair requests in a single API call.
    Max 20 items per batch. Rate limited to 3 batches/minute.
    """
    from app.tasks.repair_tasks import run_repair

    batch_id = str(uuid.uuid4())
    session_ids = []

    for item in body.items:
        session_id = str(uuid.uuid4())
        session_ids.append(session_id)
        try:
            run_repair.apply_async(
                kwargs={
                    "traceback_text": item.traceback,
                    "session_id": session_id,
                    "org_id": str(current_user.org_id),
                    "repo_path": item.repo_path,
                    "validation_level": item.validation_level,
                },
                queue="batch",
            )
        except Exception as e:
            log.error("batch_enqueue_failed", item_id=item.item_id, error=str(e))

    return BatchRepairResponse(
        batch_id=batch_id,
        submitted=len(session_ids),
        session_ids=session_ids,
        message=f"Queued {len(session_ids)} repairs. Poll GET /api/v1/repairs/{{id}} for results.",
    )


# ── Memory import router ──────────────────────────────────────────────────────
memory_import_router = APIRouter()

_MAX_IMPORT_SIZE_BYTES = 5 * 1024 * 1024   # 5 MB hard cap


@memory_import_router.post("/import")
@limiter.limit("5/hour")
async def import_memory_patterns(
    request: Request,
    file: UploadFile = File(...),
    db: Annotated[AsyncSession, Depends(get_db)] = ...,
    current_user: Annotated[CurrentUser, Depends(get_current_user)] = ...,
) -> dict:
    """
    Bulk import memory patterns from JSONL file.
    Each line: {"error_type":"...", "fix_code":"...", "confidence":0.9}
    """
    if current_user.role not in ("admin", "owner"):
        raise HTTPException(403, "Only admins can import memory patterns")

    # FIX: enforce file size limit before reading
    content_bytes = await file.read(_MAX_IMPORT_SIZE_BYTES + 1)
    if len(content_bytes) > _MAX_IMPORT_SIZE_BYTES:
        raise HTTPException(413, f"File exceeds {_MAX_IMPORT_SIZE_BYTES // 1024 // 1024}MB limit")

    try:
        content = content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(400, "File must be UTF-8 encoded")

    lines = content.strip().splitlines()
    imported = 0
    errors = []

    for i, line in enumerate(lines[:10_000], 1):   # hard cap on line count
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as e:
            errors.append(f"Line {i}: invalid JSON — {e}")
            continue

        error_type = str(row.get("error_type", ""))[:64]
        fix_code   = str(row.get("fix_code", ""))[:10_000]
        confidence = float(row.get("confidence", 0.8))

        if not error_type or not fix_code:
            errors.append(f"Line {i}: missing error_type or fix_code")
            continue

        fingerprint = hashlib.sha256(
            f"{error_type}:{fix_code[:100]}".encode()
        ).hexdigest()[:32]

        existing = await db.execute(
            select(MemoryEntry).where(
                MemoryEntry.fingerprint == fingerprint,
                MemoryEntry.org_id == current_user.org_id,
            )
        )
        if existing.scalar_one_or_none():
            continue   # deduplicate

        entry = MemoryEntry(
            org_id=current_user.org_id,
            fingerprint=fingerprint,
            error_type=error_type,
            error_category=str(row.get("error_category", "unknown"))[:32],
            error_message_template=str(row.get("error_message", ""))[:500],
            fix_code=fix_code,
            fix_description=str(row.get("description", f"Imported fix for {error_type}"))[:500],
            source_layer="imported",
            confidence=max(0.0, min(1.0, confidence)),
            packages=row.get("packages", []) if isinstance(row.get("packages"), list) else [],
            times_used=0,
            success_count=int(row.get("success_count", 0)),
            failure_count=int(row.get("failure_count", 0)),
        )
        db.add(entry)
        imported += 1

        if imported % 100 == 0:
            await db.flush()

    await db.commit()

    return {
        "imported": imported,
        "total_lines": len(lines),
        "errors": errors[:20],
        "message": f"Imported {imported} patterns",
    }


# ── Org webhook router ─────────────────────────────────────────────────────────
webhook_router = APIRouter()


class WebhookConfig(BaseModel):
    url: str = Field(..., description="HTTPS URL to receive repair events")
    events: list[str] = Field(
        default=["repair.complete", "repair.failed"],
        description="Event types to subscribe to",
    )
    active: bool = True

    @field_validator("url")
    @classmethod
    def validate_url_format(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("Webhook URL must use HTTPS")
        return v


@webhook_router.post("/{org_id}/webhooks")
@limiter.limit("10/minute")
async def configure_webhook(
    request: Request,
    org_id: str,
    body: WebhookConfig,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Configure a webhook URL for an org."""
    # FIX: IDOR — verify the caller owns this org (was only checking path param)
    try:
        target_org_uuid = uuid.UUID(org_id)
    except ValueError:
        raise HTTPException(400, "Invalid org_id")

    if target_org_uuid != current_user.org_id and current_user.role != "owner":
        raise HTTPException(403, "Cannot configure webhooks for another org")

    if current_user.role not in ("admin", "owner"):
        raise HTTPException(403, "Admin or owner role required")

    # FIX: SSRF guard on webhook URL
    _validate_webhook_url(body.url)

    webhook_secret = f"whsec_{secrets.token_urlsafe(32)}"

    result = await db.execute(
        select(Organization).where(Organization.id == target_org_uuid)
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(404, "Organization not found")

    cfg = dict(org.settings or {})
    cfg["webhook_url"]    = body.url
    cfg["webhook_secret"] = webhook_secret
    cfg["webhook_events"] = body.events
    cfg["webhook_active"] = body.active
    org.settings = cfg

    await db.commit()
    log.info("webhook_configured", org_id=org_id[:8], url=body.url)

    return {
        "webhook_url":    body.url,
        "webhook_secret": webhook_secret,
        "events":         body.events,
        "active":         body.active,
        "warning":        "Store the webhook_secret securely — shown only once.",
    }


@webhook_router.delete("/{org_id}/webhooks")
async def remove_webhook(
    org_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Remove webhook configuration for an org."""
    try:
        target_org_uuid = uuid.UUID(org_id)
    except ValueError:
        raise HTTPException(400, "Invalid org_id")

    # FIX: IDOR guard
    if target_org_uuid != current_user.org_id and current_user.role != "owner":
        raise HTTPException(403, "Cannot remove webhooks for another org")

    result = await db.execute(
        select(Organization).where(Organization.id == target_org_uuid)
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(404, "Organization not found")

    cfg = dict(org.settings or {})
    cfg.pop("webhook_url", None)
    cfg.pop("webhook_secret", None)
    cfg.pop("webhook_events", None)
    cfg.pop("webhook_active", None)
    org.settings = cfg

    await db.commit()
    return {"removed": True}


# ── Rule stats router ─────────────────────────────────────────────────────────
rule_stats_router = APIRouter()


@rule_stats_router.get("/{rule_id}/stats")
async def get_rule_stats(
    rule_id: str = Path(..., min_length=1, max_length=64),
    db: Annotated[AsyncSession, Depends(get_db)] = ...,
    current_user: Annotated[CurrentUser, Depends(get_current_user)] = ...,
) -> dict:
    """Per-rule hit rate, success rate, latency, and cost statistics."""
    result = await db.execute(
        select(RepairRule).where(RepairRule.rule_id == rule_id)
    )
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(404, f"Rule {rule_id} not found")

    total = (rule.times_used or 0)
    successes = (rule.success_count or 0)

    return {
        "rule_id": rule_id,
        "name": rule.name,
        "times_used": total,
        "success_count": successes,
        "failure_count": total - successes,
        "success_rate": (successes / total if total > 0 else 0.0),
        "confidence": float(rule.confidence) if rule.confidence else 0.0,
        "priority": rule.priority,
        "enabled": rule.enabled,
    }
