"""AutoFix AI v5.0 — Memory API"""
from fastapi import APIRouter, Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated
from app.core.database import get_db
from app.dependencies import get_current_user, CurrentUser
from app.models.models import MemoryEntry, WikiPage

router = APIRouter()

@router.get("")
async def list_memory(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    limit: int = 50, offset: int = 0,
) -> dict:
    q = select(MemoryEntry).where(
        (MemoryEntry.org_id == current_user.org_id) | (MemoryEntry.org_id.is_(None))
    ).order_by(MemoryEntry.confidence.desc()).limit(limit).offset(offset)
    result = await db.execute(q)
    entries = result.scalars().all()
    return {"items": [{"id": str(e.id), "error_type": e.error_type, "confidence": float(e.confidence),
                       "fix_description": e.fix_description, "source_layer": e.source_layer,
                       "success_count": e.success_count} for e in entries]}

@router.get("/stats")
async def memory_stats(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    total = await db.scalar(select(func.count(MemoryEntry.id)))
    high_conf = await db.scalar(select(func.count(MemoryEntry.id)).where(MemoryEntry.confidence >= 0.85))
    wiki_count = await db.scalar(select(func.count(WikiPage.id)))
    return {"total_entries": total, "high_confidence_entries": high_conf, "wiki_pages": wiki_count}

@router.get("/wiki")
async def list_wiki(db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    result = await db.execute(select(WikiPage).order_by(WikiPage.view_count.desc()).limit(50))
    pages = result.scalars().all()
    return {"items": [{"slug": p.slug, "title": p.title, "category": p.category} for p in pages]}

@router.get("/wiki/{slug:path}")
async def get_wiki_page(slug: str, db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    from fastapi import HTTPException
    result = await db.execute(select(WikiPage).where(WikiPage.slug == slug))
    page = result.scalar_one_or_none()
    if not page:
        raise HTTPException(404, "Wiki page not found")
    page.view_count += 1
    await db.commit()
    return {"slug": page.slug, "title": page.title, "content": page.content, "category": page.category}
