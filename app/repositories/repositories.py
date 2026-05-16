"""
AutoFix AI v5.0 — Repository Layer
Thin data access objects — keeps query logic out of routes.
"""
from __future__ import annotations
import uuid
from datetime import datetime, timezone
from typing import Sequence

from sqlalchemy import select, func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import (
    AuditLog, MemoryEntry, Organization, RepairRule,
    RepairSession, User, WikiPage,
)


class RepairSessionRepository:
    def __init__(self, session: AsyncSession):
        self._s = session

    async def get(self, session_id: uuid.UUID) -> RepairSession | None:
        result = await self._s.execute(
            select(RepairSession).where(RepairSession.id == session_id)
        )
        return result.scalar_one_or_none()

    async def list_for_org(
        self, org_id: uuid.UUID, *, limit: int = 50, offset: int = 0,
        status: str | None = None, error_type: str | None = None,
    ) -> Sequence[RepairSession]:
        q = select(RepairSession).where(
            RepairSession.org_id == org_id
        ).order_by(RepairSession.created_at.desc()).limit(limit).offset(offset)
        if status:
            q = q.where(RepairSession.status == status)
        if error_type:
            q = q.where(RepairSession.error_type == error_type)
        result = await self._s.execute(q)
        return result.scalars().all()

    async def count_for_org(self, org_id: uuid.UUID) -> int:
        return await self._s.scalar(
            select(func.count(RepairSession.id)).where(RepairSession.org_id == org_id)
        ) or 0

    async def count_this_month(self, org_id: uuid.UUID) -> int:
        from datetime import date
        start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0)
        return await self._s.scalar(
            select(func.count(RepairSession.id)).where(
                RepairSession.org_id == org_id,
                RepairSession.created_at >= start,
            )
        ) or 0

    async def update_status(
        self, session_id: uuid.UUID, status: str,
        source_layer: str | None = None,
        final_patch: str | None = None,
        confidence: float | None = None,
        llm_cost: float = 0.0,
        elapsed_ms: int | None = None,
    ) -> None:
        values: dict = {
            "status": status,
            "completed_at": datetime.now(timezone.utc),
        }
        if source_layer:
            values["source_layer"] = source_layer
        if final_patch:
            values["final_patch"] = final_patch
        if confidence is not None:
            values["confidence"] = confidence
        if llm_cost:
            values["llm_cost_usd"] = llm_cost
        if elapsed_ms:
            values["total_elapsed_ms"] = elapsed_ms

        await self._s.execute(
            update(RepairSession).where(RepairSession.id == session_id).values(**values)
        )

    async def get_by_fingerprint(
        self, fingerprint: str, org_id: uuid.UUID
    ) -> list[RepairSession]:
        result = await self._s.execute(
            select(RepairSession).where(
                RepairSession.fingerprint == fingerprint,
                RepairSession.org_id == org_id,
                RepairSession.status == "fixed",
            ).order_by(RepairSession.created_at.desc()).limit(5)
        )
        return list(result.scalars().all())


class MemoryRepository:
    def __init__(self, session: AsyncSession):
        self._s = session

    async def top_by_confidence(
        self, org_id: uuid.UUID | None = None, limit: int = 100
    ) -> Sequence[MemoryEntry]:
        q = select(MemoryEntry).where(
            MemoryEntry.confidence >= 0.85
        ).order_by(MemoryEntry.confidence.desc()).limit(limit)
        if org_id:
            q = q.where(
                (MemoryEntry.org_id == org_id) | (MemoryEntry.org_id.is_(None))
            )
        result = await self._s.execute(q)
        return result.scalars().all()

    async def stats(self, org_id: uuid.UUID) -> dict:
        total = await self._s.scalar(select(func.count(MemoryEntry.id)))
        org_count = await self._s.scalar(
            select(func.count(MemoryEntry.id)).where(MemoryEntry.org_id == org_id)
        )
        wiki_count = await self._s.scalar(select(func.count(WikiPage.id)))
        return {
            "total_global": total or 0,
            "org_private": org_count or 0,
            "wiki_pages": wiki_count or 0,
        }


class RuleRepository:
    def __init__(self, session: AsyncSession):
        self._s = session

    async def get_active(self) -> Sequence[RepairRule]:
        result = await self._s.execute(
            select(RepairRule)
            .where(RepairRule.is_active == True)
            .order_by(RepairRule.priority)
        )
        return result.scalars().all()

    async def increment_hit(self, rule_id: str, success: bool = True) -> None:
        await self._s.execute(
            update(RepairRule).where(RepairRule.rule_id == rule_id).values(
                hit_count=RepairRule.hit_count + 1,
                success_count=RepairRule.success_count + (1 if success else 0),
                last_hit_at=datetime.now(timezone.utc),
            )
        )


class AuditRepository:
    def __init__(self, session: AsyncSession):
        self._s = session

    async def append(
        self,
        action: str,
        org_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        session_id: uuid.UUID | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        metadata: dict | None = None,
        ip_address: str | None = None,
    ) -> AuditLog:
        from app.core.security import compute_audit_entry_hash
        # Get last entry hash for chain
        last = await self._s.scalar(
            select(AuditLog.entry_hash)
            .where(AuditLog.org_id == org_id)
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
        entry = AuditLog(
            org_id=org_id,
            user_id=user_id,
            session_id=session_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata=metadata or {},
            ip_address=ip_address,
            prev_hash=last,
        )
        self._s.add(entry)
        await self._s.flush()  # get entry.id

        entry.entry_hash = compute_audit_entry_hash(
            str(entry.id),
            str(org_id) if org_id else None,
            action,
            metadata or {},
            last,
        )
        return entry
