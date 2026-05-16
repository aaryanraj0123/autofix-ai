"""
AutoFix AI v5.0 — Keyset (cursor-based) pagination
O(1) pagination that doesn't slow down on page 10,000.
Standard offset pagination degrades as OFFSET n → O(n) table scan.
Keyset is O(1) via the B-tree index on (created_at DESC, id DESC).

Usage:
    GET /api/v1/repairs?limit=50
    GET /api/v1/repairs?cursor=<opaque_cursor>&limit=50
    Response includes next_cursor if more pages exist.
"""
from __future__ import annotations
import base64
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class CursorPage:
    items: list[Any]
    next_cursor: str | None
    has_more: bool
    total_in_page: int


def encode_cursor(created_at: datetime, row_id: uuid.UUID) -> str:
    """Encode a pagination cursor from (created_at, id) pair."""
    data = {"ts": created_at.isoformat(), "id": str(row_id)}
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID] | None:
    """Decode a pagination cursor. Returns None on invalid cursor."""
    try:
        # Restore base64 padding
        padded = cursor + "=" * (4 - len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode())
        dt = datetime.fromisoformat(data["ts"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt, uuid.UUID(data["id"])
    except Exception:
        return None


async def paginate_repair_sessions(
    session: AsyncSession,
    org_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = 50,
    status_filter: str | None = None,
    error_type_filter: str | None = None,
    source_layer_filter: str | None = None,
) -> CursorPage:
    """
    Keyset pagination for repair sessions.
    Index: (org_id, created_at DESC, id DESC)
    Fetches limit+1 to detect if there's a next page.
    """
    from app.models.models import RepairSession

    q = select(RepairSession).where(RepairSession.org_id == org_id)

    # Apply filters
    if status_filter:
        q = q.where(RepairSession.status == status_filter)
    if error_type_filter:
        q = q.where(RepairSession.error_type == error_type_filter)
    if source_layer_filter:
        q = q.where(RepairSession.source_layer == source_layer_filter)

    # Apply cursor
    if cursor:
        decoded = decode_cursor(cursor)
        if decoded:
            cursor_ts, cursor_id = decoded
            # WHERE (created_at < cursor_ts) OR (created_at = cursor_ts AND id < cursor_id)
            q = q.where(
                or_(
                    RepairSession.created_at < cursor_ts,
                    and_(
                        RepairSession.created_at == cursor_ts,
                        RepairSession.id < cursor_id,
                    )
                )
            )

    # Order and fetch limit+1 to detect next page
    q = q.order_by(
        RepairSession.created_at.desc(),
        RepairSession.id.desc()
    ).limit(limit + 1)

    result = await session.execute(q)
    rows = result.scalars().all()

    has_more = len(rows) > limit
    items = rows[:limit]

    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_cursor(last.created_at, last.id)

    return CursorPage(
        items=list(items),
        next_cursor=next_cursor,
        has_more=has_more,
        total_in_page=len(items),
    )


async def paginate_memory_entries(
    session: AsyncSession,
    org_id: uuid.UUID | None,
    cursor: str | None = None,
    limit: int = 50,
    min_confidence: float = 0.0,
) -> CursorPage:
    """Keyset pagination for memory entries (ordered by confidence DESC, id DESC)."""
    from app.models.models import MemoryEntry

    q = select(MemoryEntry).where(
        (MemoryEntry.org_id == org_id) | (MemoryEntry.org_id.is_(None)),
        MemoryEntry.human_rejected == False,
        MemoryEntry.confidence >= min_confidence,
    )

    if cursor:
        decoded = decode_cursor(cursor)
        if decoded:
            cursor_ts, cursor_id = decoded
            q = q.where(
                or_(
                    MemoryEntry.last_used_at < cursor_ts,
                    and_(
                        MemoryEntry.last_used_at == cursor_ts,
                        MemoryEntry.id < cursor_id,
                    )
                )
            )

    q = q.order_by(
        MemoryEntry.confidence.desc(),
        MemoryEntry.last_used_at.desc(),
        MemoryEntry.id.desc(),
    ).limit(limit + 1)

    result = await session.execute(q)
    rows = result.scalars().all()

    has_more = len(rows) > limit
    items = rows[:limit]

    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_cursor(last.last_used_at, last.id)

    return CursorPage(
        items=list(items),
        next_cursor=next_cursor,
        has_more=has_more,
        total_in_page=len(items),
    )
