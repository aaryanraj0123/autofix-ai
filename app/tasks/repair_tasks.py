"""
AutoFix AI v5.0 — Celery Tasks
Async task wrappers for repair pipeline.
Priority queues: urgent (CI/prod) > batch (dev) > maintenance.
"""
from __future__ import annotations
import asyncio
import uuid
from typing import Any

import structlog
from celery import Celery, Task
from celery.schedules import crontab
from kombu import Exchange, Queue

from app.core.config import settings

log = structlog.get_logger(__name__)

# ── Celery App ─────────────────────────────────────────────────────────────────
celery_app = Celery("autofix")

celery_app.conf.update(
    broker_url=settings.celery_broker,
    result_backend=settings.celery_backend,

    # Serialization
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",

    # Reliability
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_concurrency=8,
    worker_max_tasks_per_child=200,

    # Queues
    task_default_queue="batch",
    task_queues=(
        Queue("urgent",      Exchange("urgent"),      routing_key="urgent",
              queue_arguments={"x-max-priority": 10}),
        Queue("batch",       Exchange("batch"),        routing_key="batch"),
        Queue("maintenance", Exchange("maintenance"),  routing_key="maintenance"),
        Queue("dlq",         Exchange("dlq"),          routing_key="dlq"),
    ),

    # Beat schedule (maintenance tasks)
    beat_schedule={
        "warm-cache-every-30min": {
            "task": "app.tasks.repair_tasks.warm_cache",
            "schedule": crontab(minute="*/30"),
            "options": {"queue": "maintenance"},
        },
        "consolidate-memory-hourly": {
            "task": "app.tasks.repair_tasks.consolidate_memory",
            "schedule": crontab(minute=0),
            "options": {"queue": "maintenance"},
        },
        "process-outbox-every-5s": {
            "task": "app.tasks.repair_tasks.process_outbox",
            "schedule": 5.0,  # every 5 seconds
            "options": {"queue": "maintenance"},
        },
        "cleanup-expired-tokens-daily": {
            "task": "app.tasks.repair_tasks.cleanup_expired_tokens",
            "schedule": crontab(hour=2, minute=0),
            "options": {"queue": "maintenance"},
        },
    },

    # Retry policy
    task_default_retry_delay=60,
    task_max_retries=3,
)


def _run_async(coro):
    """Run an async coroutine in a Celery task."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(asyncio.run, coro)
                return future.result()
        return loop.run_until_complete(coro)
    except RuntimeError:
        return asyncio.run(coro)


# ── Repair Tasks ──────────────────────────────────────────────────────────────
@celery_app.task(
    bind=True,
    name="app.tasks.repair_tasks.run_repair",
    queue="batch",
    max_retries=3,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
)
def run_repair(self: Task, repair_data: dict) -> dict:
    """
    Async repair task — collects all SSE events and returns final result.
    Used for background repairs without a live SSE connection.
    """
    async def _run():
        from app.core.database import AsyncSessionFactory
        from redis.asyncio import from_url as redis_from_url
        from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest
        from app.services.cache_service import CacheService
        from app.services.memory_service import MemoryService
        from app.services.llm_service import LLMService
        from app.services.rule_engine import RuleEngine
        from app.services.sandbox import SandboxService
        from app.services.embedding_service import EmbeddingService

        redis = redis_from_url(settings.REDIS_URL)
        orchestrator = RepairOrchestrator(
            rule_engine=RuleEngine(),
            cache_service=CacheService(redis),
            memory_service=MemoryService(),
            llm_service=LLMService(),
            sandbox_service=SandboxService(),
            embedding_service=EmbeddingService(),
        )

        request = RepairRequest(**repair_data)
        session_id = str(uuid.uuid4())
        events = []

        async for event in orchestrator.repair(request, session_id):
            events.append({"type": event.event_type, "payload": event.payload})
            if event.event_type == "REPAIR_COMPLETE":
                break

        await redis.aclose()
        return {
            "session_id": session_id,
            "events": events,
            "final": events[-1] if events else None,
        }

    return _run_async(_run())


@celery_app.task(
    bind=True,
    name="app.tasks.repair_tasks.run_urgent_repair",
    queue="urgent",
    max_retries=3,
    priority=9,
)
def run_urgent_repair(self: Task, repair_data: dict) -> dict:
    """High-priority repair for CI/production incidents."""
    repair_data["validation_level"] = repair_data.get("validation_level", "tests")
    return run_repair(repair_data)


# ── GitHub-specific task ──────────────────────────────────────────────────────
async def enqueue_github_repair(
    traceback: str,
    repo_name: str,
    commit_sha: str,
    branch: str,
    run_id: str,
    installation_id: str,
) -> str:
    """Enqueue an urgent repair triggered by GitHub CI failure."""
    task_id = run_urgent_repair.apply_async(
        kwargs={
            "repair_data": {
                "traceback_text": traceback,
                "repo_url": f"https://github.com/{repo_name}",
                "commit_sha": commit_sha,
                "branch": branch,
                "github_repo": repo_name,
                "github_run_id": run_id,
                "validation_level": "basic",
            }
        },
        task_id=str(uuid.uuid4()),
        queue="urgent",
    )
    return task_id.id


# ── Maintenance Tasks ─────────────────────────────────────────────────────────
@celery_app.task(name="app.tasks.repair_tasks.warm_cache", queue="maintenance")
def warm_cache() -> dict:
    """Pre-warm Redis L1 cache with highest-confidence memory entries."""
    async def _run():
        from redis.asyncio import from_url as redis_from_url
        from sqlalchemy.ext.asyncio import AsyncSessionFactory
        from sqlalchemy import select
        from app.services.cache_service import CacheService
        from app.models.models import MemoryEntry

        redis = redis_from_url(settings.REDIS_URL)
        cache = CacheService(redis)

        from app.core.database import AsyncSessionFactory as AF
        async with AF() as session:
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
        return {"warmed": warmed}

    return _run_async(_run())


@celery_app.task(name="app.tasks.repair_tasks.consolidate_memory", queue="maintenance")
def consolidate_memory() -> dict:
    """Recalculate confidence scores for all memory entries."""
    async def _run():
        from app.core.database import AsyncSessionFactory
        from sqlalchemy import select
        from app.models.models import MemoryEntry
        from app.services.memory_service import MemoryService

        mem = MemoryService()
        async with AsyncSessionFactory() as session:
            result = await session.execute(select(MemoryEntry))
            entries = result.scalars().all()
            updated = 0
            for e in entries:
                new_conf = mem._compute_confidence(
                    e.success_count, e.failure_count, e.last_used_at,
                    e.success_count + e.failure_count
                )
                if abs(float(e.confidence) - new_conf) > 0.005:
                    e.confidence = new_conf
                    updated += 1
            await session.commit()
        return {"updated": updated}

    return _run_async(_run())


@celery_app.task(name="app.tasks.repair_tasks.process_outbox", queue="maintenance")
def process_outbox() -> dict:
    """Process pending outbox messages (transactional outbox pattern)."""
    async def _run():
        from app.core.database import AsyncSessionFactory
        from sqlalchemy import select, update
        from datetime import datetime, timezone
        from app.models.models import OutboxMessage

        processed = 0
        async with AsyncSessionFactory() as session:
            result = await session.execute(
                select(OutboxMessage)
                .where(OutboxMessage.processed_at.is_(None))
                .order_by(OutboxMessage.created_at.asc())
                .limit(100)
                .with_for_update(skip_locked=True)
            )
            messages = result.scalars().all()

            for msg in messages:
                try:
                    # TODO: dispatch to external systems (Slack, webhook, etc.)
                    msg.processed_at = datetime.now(timezone.utc)
                    processed += 1
                except Exception as e:
                    msg.retry_count += 1
                    msg.last_error = str(e)

            await session.commit()
        return {"processed": processed}

    return _run_async(_run())


@celery_app.task(name="app.tasks.repair_tasks.cleanup_expired_tokens", queue="maintenance")
def cleanup_expired_tokens() -> dict:
    """Remove expired refresh tokens from the database."""
    async def _run():
        from app.core.database import AsyncSessionFactory
        from sqlalchemy import delete
        from datetime import datetime, timezone
        from app.models.models import RefreshToken

        async with AsyncSessionFactory() as session:
            result = await session.execute(
                delete(RefreshToken).where(
                    RefreshToken.expires_at < datetime.now(timezone.utc)
                )
            )
            await session.commit()
        return {"deleted": result.rowcount}

    return _run_async(_run())
