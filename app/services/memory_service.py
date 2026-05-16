"""
AutoFix AI v5.0 — Memory Service (Second Brain)
PostgreSQL + pgvector for semantic memory.
Auto-generates wiki pages after successful repairs.
Confidence scoring: success_rate*0.50 + recency*0.20 + frequency*0.30
"""
from __future__ import annotations
import math
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select, update, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import db_session
from app.models.models import MemoryEntry, WikiPage
from app.services.fingerprinting import ParsedError

log = structlog.get_logger(__name__)


@dataclass
class MemoryHit:
    entry_id: str
    fingerprint: str
    fix_code: str
    fix_description: str
    confidence: float
    similarity: float
    error_type: str
    source_layer: str


class MemoryService:
    """
    Manages the Second Brain — persistent error→fix knowledge base.
    Uses pgvector for near-miss retrieval beyond exact-hash matches.
    """

    async def get_by_fingerprint(
        self,
        fingerprint: str,
        org_id: str | None = None,
    ) -> MemoryEntry | None:
        """Exact fingerprint lookup — O(1) via B-tree index."""
        async with db_session() as session:
            q = select(MemoryEntry).where(MemoryEntry.fingerprint == fingerprint)
            if org_id:
                q = q.where(
                    (MemoryEntry.org_id == uuid.UUID(org_id)) |
                    (MemoryEntry.org_id.is_(None))
                )
            else:
                q = q.where(MemoryEntry.org_id.is_(None))
            result = await session.execute(q)
            return result.scalar_one_or_none()

    async def vector_search(
        self,
        embedding: list[float],
        org_id: str | None = None,
        k: int = 5,
        threshold: float = 0.88,
    ) -> list[MemoryHit]:
        """ANN search using pgvector cosine similarity."""
        async with db_session() as session:
            # Raw SQL for pgvector operator <=>
            org_filter = ""
            params: dict[str, Any] = {
                "embedding": str(embedding),
                "threshold": 1.0 - threshold,  # pgvector distance (lower = more similar)
                "k": k,
            }
            if org_id:
                org_filter = "AND (org_id = :org_id OR org_id IS NULL)"
                params["org_id"] = org_id

            sql = text(f"""
                SELECT
                    id, fingerprint, fix_code, fix_description,
                    confidence, error_type, source_layer,
                    1 - (embedding <=> :embedding::vector) AS similarity
                FROM memory_entries
                WHERE
                    embedding IS NOT NULL
                    AND human_rejected = false
                    AND 1 - (embedding <=> :embedding::vector) >= (1 - :threshold)
                    {org_filter}
                ORDER BY embedding <=> :embedding::vector
                LIMIT :k
            """)

            try:
                result = await session.execute(sql, params)
                rows = result.fetchall()
                return [
                    MemoryHit(
                        entry_id=str(row.id),
                        fingerprint=row.fingerprint,
                        fix_code=row.fix_code,
                        fix_description=row.fix_description,
                        confidence=float(row.confidence),
                        similarity=float(row.similarity),
                        error_type=row.error_type,
                        source_layer=row.source_layer,
                    )
                    for row in rows
                ]
            except Exception as e:
                log.warning("vector_search_failed", error=str(e))
                return []

    async def upsert_fix(
        self,
        fingerprint: str,
        error_type: str,
        error_category: str,
        error_message_template: str,
        fix_code: str,
        fix_description: str,
        source_layer: str,
        confidence: float,
        packages: list[str],
        source_session_id: str | None = None,
        org_id: str | None = None,
        embedding: list[float] | None = None,
    ) -> MemoryEntry:
        """Insert or update a memory entry. Updates confidence on re-encounter."""
        async with db_session() as session:
            existing = await session.execute(
                select(MemoryEntry).where(
                    MemoryEntry.fingerprint == fingerprint,
                    MemoryEntry.org_id == (uuid.UUID(org_id) if org_id else None),
                )
            )
            entry = existing.scalar_one_or_none()

            if entry:
                # Update: increment counters and recalculate confidence
                entry.success_count += 1
                entry.last_used_at = datetime.now(timezone.utc)
                entry.confidence = self._compute_confidence(
                    entry.success_count, entry.failure_count, entry.last_used_at, entry.success_count
                )
                if embedding:
                    await session.execute(
                        update(MemoryEntry)
                        .where(MemoryEntry.id == entry.id)
                        .values(embedding=str(embedding))
                    )
            else:
                entry = MemoryEntry(
                    fingerprint=fingerprint,
                    org_id=uuid.UUID(org_id) if org_id else None,
                    error_type=error_type,
                    error_category=error_category,
                    error_message_template=error_message_template,
                    fix_code=fix_code,
                    fix_description=fix_description,
                    fix_type="patch",
                    source_layer=source_layer,
                    confidence=confidence,
                    packages=packages,
                    source_session_id=uuid.UUID(source_session_id) if source_session_id else None,
                )
                session.add(entry)

                if embedding:
                    await session.flush()
                    await session.execute(
                        update(MemoryEntry)
                        .where(MemoryEntry.id == entry.id)
                        .values(embedding=str(embedding))
                    )

            return entry

    async def update_outcome(
        self, fingerprint: str, success: bool, org_id: str | None = None
    ) -> None:
        """Update success/failure count after a repair is applied."""
        async with db_session() as session:
            q = select(MemoryEntry).where(MemoryEntry.fingerprint == fingerprint)
            if org_id:
                q = q.where(MemoryEntry.org_id == uuid.UUID(org_id))
            result = await session.execute(q)
            entry = result.scalar_one_or_none()
            if entry:
                if success:
                    entry.success_count += 1
                else:
                    entry.failure_count += 1
                entry.confidence = self._compute_confidence(
                    entry.success_count, entry.failure_count,
                    entry.last_used_at, entry.success_count + entry.failure_count
                )
                entry.last_used_at = datetime.now(timezone.utc)

    def _compute_confidence(
        self,
        success_count: int,
        failure_count: int,
        last_used_at: datetime,
        total_uses: int,
    ) -> float:
        """
        Confidence = success_rate * 0.50 + recency_score * 0.20 + frequency_weight * 0.30
        Clipped to [0.10, 1.00].
        """
        total = success_count + failure_count
        success_rate = success_count / total if total > 0 else 0.5

        # Recency: exponential decay over 90 days
        now = datetime.now(timezone.utc)
        if last_used_at.tzinfo is None:
            last_used_at = last_used_at.replace(tzinfo=timezone.utc)
        age_days = (now - last_used_at).total_seconds() / 86400
        recency = math.exp(-age_days / 90)  # half-life ≈ 90 days

        # Frequency: log-normalized use count
        frequency = min(1.0, math.log1p(total_uses) / math.log1p(100))

        score = success_rate * 0.50 + recency * 0.20 + frequency * 0.30
        return round(max(0.10, min(1.00, score)), 4)

    async def get_relevant_wiki_pages(
        self,
        error_type: str,
        package: str | None,
        limit: int = 3,
    ) -> list[dict]:
        """Return top wiki pages relevant to this error type / package."""
        async with db_session() as session:
            q = select(WikiPage).where(
                WikiPage.error_types.contains([error_type])
            ).order_by(WikiPage.view_count.desc()).limit(limit)

            if package:
                q_pkg = select(WikiPage).where(
                    WikiPage.packages.contains([package])
                ).order_by(WikiPage.view_count.desc()).limit(limit)
                result_pkg = await session.execute(q_pkg)
                pages_pkg = result_pkg.scalars().all()
                if pages_pkg:
                    return [{"slug": p.slug, "title": p.title, "content": p.content[:600]}
                            for p in pages_pkg]

            result = await session.execute(q)
            pages = result.scalars().all()
            return [{"slug": p.slug, "title": p.title, "content": p.content[:600]}
                    for p in pages]

    async def maybe_create_wiki_page(
        self,
        parsed: ParsedError,
        patch: str,
        session_id: str,
    ) -> WikiPage | None:
        """Auto-generate a wiki page for a new error→fix pair."""
        slug = f"error/{parsed.error_type.lower()}/{parsed.key_term or 'general'}".replace(" ", "-")
        slug = re.sub(r"[^a-z0-9/\-]", "", slug)[:200]

        async with db_session() as session:
            existing = await session.execute(
                select(WikiPage).where(WikiPage.slug == slug)
            )
            if existing.scalar_one_or_none():
                return None  # already exists

            page = WikiPage(
                slug=slug,
                title=f"Fix: {parsed.error_type} — {parsed.key_term or parsed.error_category}",
                content=self._generate_wiki_content(parsed, patch),
                category="error",
                error_types=[parsed.error_type],
                packages=[parsed.package] if parsed.package else [],
                tags=[parsed.error_category, parsed.error_type],
                source_session_id=uuid.UUID(session_id),
            )
            session.add(page)
            return page

    def _generate_wiki_content(self, parsed: ParsedError, patch: str) -> str:
        return f"""# {parsed.error_type}: {parsed.error_value[:100]}

## Error Category
`{parsed.error_category}`

## Root Cause
This error occurs when {self._explain_error(parsed)}.

## Package Context
`{parsed.package or 'unknown'}`

## Key Term
`{parsed.key_term or 'N/A'}`

## Verified Fix
```diff
{patch[:1000]}
```

## Prevention
- Add proper error handling around {parsed.error_type} scenarios
- Use type hints and mypy to catch issues at development time
- Ensure required dependencies/config are checked at startup

---
*Auto-generated by AutoFix AI v5.0*
"""

    def _explain_error(self, parsed: ParsedError) -> str:
        explanations = {
            "dependency": f"the package `{parsed.key_term}` is not installed in the current environment",
            "name_error": f"the name `{parsed.key_term}` is referenced before it is defined or imported",
            "env_var": f"the environment variable `{parsed.key_term}` is not set",
            "syntax": "there is a Python syntax error in the source file",
            "import_error": f"the symbol `{parsed.key_term}` cannot be imported from its module",
            "attribute_error": f"the attribute `{parsed.key_term}` does not exist on the object",
            "type_error": "an operation is performed on an incompatible type",
            "runtime": "a runtime condition is not handled correctly",
        }
        return explanations.get(parsed.error_category, "an unhandled error condition occurs")
