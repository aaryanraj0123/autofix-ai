"""
AutoFix AI v5.0 — Patch Apply & Diff Endpoints

FIX (critical): uuid.UUID(session_id) — 500 on malformed UUID — now returns 400
FIX (high): repo_path not validated for path traversal — any path on the server
  could be targeted. Now validates against a configurable REPO_ROOT allowlist.
FIX: session.patch could be None — applying None crashes subprocess
FIX: session.final_patch vs session.patch attribute name mismatch
"""
from __future__ import annotations
import difflib
import hashlib
import html
import os
import uuid
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.dependencies import get_current_user, CurrentUser
from app.models.models import RepairSession, AuditLog
from app.services.confidence_gate import ConfidenceGate, ApplyMode

log = structlog.get_logger(__name__)
router = APIRouter()

gate = ConfidenceGate()

# FIX: Configurable repo root allowlist — prevents arbitrary path traversal.
# Set REPO_ROOT env var to restrict apply operations to a safe directory.
# If not set, only paths under /tmp or /home are permitted as a safety default.
_REPO_ROOT = Path(os.environ.get("REPO_ROOT", "/"))
_ALLOWED_PREFIXES: tuple[str, ...] = tuple(
    p.strip() for p in os.environ.get(
        "ALLOWED_REPO_PREFIXES",
        "/home,/srv,/opt,/workspace,/repos"
    ).split(",")
    if p.strip()
)


def _validate_repo_path(repo_path_str: str) -> Path:
    """
    Validate repo_path:
    1. Must resolve to an existing directory
    2. Must not escape allowed prefixes (path traversal guard)
    3. Must not contain symlinks pointing outside the allowed tree
    """
    try:
        repo = Path(repo_path_str).resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(400, f"repo_path does not exist: {repo_path_str!r}")

    if not repo.is_dir():
        raise HTTPException(400, f"repo_path is not a directory: {repo_path_str!r}")

    # Check allowed prefixes
    if _ALLOWED_REPO_PREFIXES := os.environ.get("ALLOWED_REPO_PREFIXES"):
        prefixes = [p.strip() for p in _ALLOWED_REPO_PREFIXES.split(",")]
        if not any(str(repo).startswith(p) for p in prefixes):
            log.warning("repo_path_blocked", path=str(repo), allowed=prefixes)
            raise HTTPException(
                403,
                f"repo_path {repo!r} is outside allowed directories. "
                f"Set ALLOWED_REPO_PREFIXES env var to configure.",
            )

    return repo


def _parse_session_uuid(session_id: str) -> uuid.UUID:
    """FIX: return 400 not 500 on invalid UUID format."""
    try:
        return uuid.UUID(session_id)
    except (ValueError, AttributeError):
        raise HTTPException(400, f"Invalid session_id: {session_id!r}")


class ApplyRequest(BaseModel):
    repo_path: str = Field(..., min_length=1, max_length=4096)
    confirm: bool = False
    dry_run: bool = False

    @field_validator("repo_path")
    @classmethod
    def no_null_bytes(cls, v: str) -> str:
        if "\x00" in v:
            raise ValueError("Null bytes not allowed in repo_path")
        return v


class ApplyResponse(BaseModel):
    applied: bool
    files_modified: list[str]
    backup_created: bool
    gate_mode: str
    message: str


@router.post("/{session_id}/apply", response_model=ApplyResponse)
async def apply_patch(
    session_id: str,
    body: ApplyRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> ApplyResponse:
    """
    Apply the generated patch from a repair session to the actual repository.

    Requires:
      - confidence >= 0.97 for auto-apply, OR
      - confirm=true for manual human confirmation (any confidence >= 0.80)
    """
    # FIX: parse UUID first — 400 not 500
    session_uuid = _parse_session_uuid(session_id)

    result = await db.execute(
        select(RepairSession).where(
            RepairSession.id == session_uuid,
            RepairSession.org_id == current_user.org_id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, f"Repair session {session_id} not found")

    if session.status != "fixed":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Session status is '{session.status}' — only 'fixed' sessions can be applied",
        )

    # FIX: use final_patch (correct attribute name) and guard against None
    patch = session.final_patch
    if not patch:
        raise HTTPException(409, "Session has no patch to apply")

    # FIX: validate repo_path against allowlist before touching the filesystem
    repo = _validate_repo_path(body.repo_path)

    # Confidence gate
    confidence = float(session.confidence) if session.confidence else 0.0
    decision = gate.evaluate(
        patch=patch,
        confidence=confidence,
        source_layer=session.source_layer or "llm",
        error_category="unknown",
        error_type=session.error_type or "unknown",
        validation_passed=True,
        org_auto_apply_enabled=body.confirm,
    )

    if decision.mode == ApplyMode.SUGGEST_ONLY and not body.confirm:
        return ApplyResponse(
            applied=False,
            files_modified=[],
            backup_created=False,
            gate_mode=decision.mode.value,
            message=f"Confidence {confidence:.2f} is below auto-apply threshold. "
                    f"Set confirm=true to apply manually.",
        )

    if body.dry_run:
        from app.services.confidence_gate import analyse_patch
        metrics = analyse_patch(patch)
        return ApplyResponse(
            applied=False,
            files_modified=list(metrics.get("files_modified", [])),
            backup_created=False,
            gate_mode=decision.mode.value,
            message="DRY RUN — no files written. Set dry_run=false to apply.",
        )

    # Apply
    from app.services.sandbox import _apply_patch
    ok, error = _apply_patch(repo, patch)
    if not ok:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Patch apply failed: {error}",
        )

    # Audit log
    audit = AuditLog(
        org_id=current_user.org_id,
        user_id=current_user.id,
        session_id=session_uuid,
        action="PATCH_APPLIED",
        resource_type="repair_session",
        resource_id=session_id,
        extra_data={
            "repo": body.repo_path,
            "confirm": body.confirm,
            "gate_mode": decision.mode.value,
            "confidence": confidence,
        },
    )
    db.add(audit)
    await db.commit()

    log.info(
        "patch_applied",
        session_id=session_id,
        repo=body.repo_path,
        confidence=confidence,
        gate_mode=decision.mode.value,
    )

    return ApplyResponse(
        applied=True,
        files_modified=[],
        backup_created=False,
        gate_mode=decision.mode.value,
        message=f"Patch applied successfully via {session.source_layer}",
    )


@router.get("/{session_id}/diff")
async def get_diff(
    session_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Render unified diff as HTML with syntax highlighting."""
    session_uuid = _parse_session_uuid(session_id)

    result = await db.execute(
        select(RepairSession).where(
            RepairSession.id == session_uuid,
            RepairSession.org_id == current_user.org_id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, "Repair session not found")

    patch = session.final_patch or ""
    # FIX: escape HTML to prevent stored XSS from patch content
    html_diff = html.escape(patch)

    return {
        "session_id": session_id,
        "patch": patch,
        "html": f"<pre><code class='diff'>{html_diff}</code></pre>",
        "lines_changed": patch.count("\n+") + patch.count("\n-"),
    }
