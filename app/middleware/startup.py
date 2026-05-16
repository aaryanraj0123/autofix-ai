"""AutoFix AI v5.0 — Startup warmup tasks."""
from __future__ import annotations
import structlog
log = structlog.get_logger(__name__)

async def warm_cache_on_startup() -> None:
    """Pre-warm Redis L1 with top 200 confidence entries at startup."""
    try:
        from redis.asyncio import from_url as redis_from_url
        from app.core.config import settings
        from app.core.database import AsyncSessionFactory
        from sqlalchemy import select
        from app.models.models import MemoryEntry
        from app.services.cache_service import CacheService

        redis = redis_from_url(settings.REDIS_URL)
        cache = CacheService(redis)

        async with AsyncSessionFactory() as session:
            result = await session.execute(
                select(MemoryEntry)
                .where(MemoryEntry.confidence >= 0.85)
                .order_by(MemoryEntry.confidence.desc())
                .limit(200)
            )
            entries = result.scalars().all()
            warmed = 0
            for e in entries:
                await cache.set_fix(e.fingerprint, e.fix_code, float(e.confidence), e.source_layer)
                warmed += 1

        await redis.aclose()
        log.info("cache_warmed", count=warmed)
    except Exception as e:
        log.warning("cache_warmup_failed", error=str(e))
