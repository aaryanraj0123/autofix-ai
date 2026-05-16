"""
AutoFix AI v5.0 — Webhook Retry Service
Transactional outbox pattern + exponential backoff + dead letter queue.

Architecture:
  1. On repair success, write OutboxMessage in same DB transaction
  2. Celery beat picks up unprocessed messages every 5s
  3. Delivers to configured webhook URLs with retry + backoff
  4. After max_retries, moves to DLQ (Slack alert)

Backoff schedule: 60s → 5m → 20m → 1h → 4h → 24h (6 attempts)
"""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import db_session
from app.models.models import OutboxMessage

log = structlog.get_logger(__name__)

# Exponential backoff delays (seconds)
RETRY_DELAYS = [60, 300, 1200, 3600, 14400, 86400]
MAX_RETRIES = len(RETRY_DELAYS)
DELIVERY_TIMEOUT = 10  # seconds per webhook attempt


def _sign_payload(payload: bytes, secret: str) -> str:
    """HMAC-SHA256 signature for webhook payload verification."""
    sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return f"sha256={sig}"


async def enqueue_webhook(
    session: AsyncSession,
    aggregate_type: str,
    aggregate_id: str,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str | None = None,
) -> OutboxMessage:
    """Write a webhook message to the outbox within an existing transaction."""
    key = idempotency_key or hashlib.sha256(
        f"{aggregate_type}:{aggregate_id}:{event_type}:{time.time()}".encode()
    ).hexdigest()[:32]

    msg = OutboxMessage(
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        event_type=event_type,
        payload=payload,
        idempotency_key=key,
    )
    session.add(msg)
    return msg


async def process_outbox_batch(batch_size: int = 100) -> dict[str, int]:
    """
    Process a batch of undelivered outbox messages.
    Called by Celery beat every 5 seconds.
    """
    processed = 0
    failed = 0
    skipped = 0

    async with db_session() as session:
        # Select unprocessed messages using SKIP LOCKED for multi-worker safety
        result = await session.execute(
            select(OutboxMessage)
            .where(
                OutboxMessage.processed_at.is_(None),
                OutboxMessage.retry_count < MAX_RETRIES,
            )
            .order_by(OutboxMessage.created_at.asc())
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        messages = result.scalars().all()

        for msg in messages:
            # Check if this retry should be delayed
            if msg.retry_count > 0:
                delay = RETRY_DELAYS[min(msg.retry_count - 1, len(RETRY_DELAYS) - 1)]
                next_attempt = msg.created_at + timedelta(seconds=delay)
                if next_attempt.tzinfo is None:
                    next_attempt = next_attempt.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) < next_attempt:
                    skipped += 1
                    continue

            success = await _deliver_message(msg)

            if success:
                msg.processed_at = datetime.now(timezone.utc)
                processed += 1
            else:
                msg.retry_count += 1
                if msg.retry_count >= MAX_RETRIES:
                    # Move to DLQ — mark as permanently failed
                    msg.last_error = f"Max retries ({MAX_RETRIES}) exceeded"
                    msg.processed_at = datetime.now(timezone.utc)  # close it out
                    await _alert_dlq(msg)
                    failed += 1

        await session.commit()

    return {"processed": processed, "failed": failed, "skipped": skipped}


async def _deliver_message(msg: OutboxMessage) -> bool:
    """Attempt delivery of a single outbox message."""
    # Get webhook URL from org settings
    webhook_url = await _get_webhook_url(msg.aggregate_id)
    if not webhook_url:
        # No webhook configured — treat as success (silently drop)
        return True

    payload = json.dumps({
        "id": str(msg.id),
        "type": msg.event_type,
        "aggregate_type": msg.aggregate_type,
        "aggregate_id": msg.aggregate_id,
        "data": msg.payload,
        "timestamp": msg.created_at.isoformat(),
        "retry_count": msg.retry_count,
    }).encode()

    webhook_secret = await _get_webhook_secret(msg.aggregate_id)
    signature = _sign_payload(payload, webhook_secret) if webhook_secret else ""

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "AutoFixAI-Webhook/5.0",
        "X-AutoFix-Event": msg.event_type,
        "X-AutoFix-Delivery": str(msg.id),
        "X-AutoFix-Signature-256": signature,
    }

    try:
        async with httpx.AsyncClient(timeout=DELIVERY_TIMEOUT) as client:
            resp = await client.post(webhook_url, content=payload, headers=headers)
            success = resp.status_code in (200, 201, 202, 204)
            log.info("webhook_delivered",
                     msg_id=str(msg.id),
                     event=msg.event_type,
                     status=resp.status_code,
                     retry=msg.retry_count)
            if not success:
                msg.last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return success
    except httpx.TimeoutException:
        msg.last_error = f"Timeout after {DELIVERY_TIMEOUT}s"
        log.warning("webhook_timeout", msg_id=str(msg.id), url=webhook_url)
        return False
    except Exception as e:
        msg.last_error = str(e)[:500]
        log.error("webhook_error", msg_id=str(msg.id), error=str(e))
        return False


async def _get_webhook_url(org_id: str) -> str | None:
    """Get configured webhook URL for an org."""
    try:
        import uuid as _uuid
        async with db_session() as session:
            from app.models.models import Organization
            from sqlalchemy import select
            result = await session.execute(
                select(Organization.settings).where(
                    Organization.id == _uuid.UUID(org_id)
                )
            )
            row = result.scalar_one_or_none()
            if row and isinstance(row, dict):
                return row.get("webhook_url")
    except Exception:
        pass
    return None


async def _get_webhook_secret(org_id: str) -> str | None:
    """Get webhook signing secret for an org."""
    try:
        import uuid as _uuid
        async with db_session() as session:
            from app.models.models import Organization
            from sqlalchemy import select
            result = await session.execute(
                select(Organization.settings).where(
                    Organization.id == _uuid.UUID(org_id)
                )
            )
            row = result.scalar_one_or_none()
            if row and isinstance(row, dict):
                return row.get("webhook_secret")
    except Exception:
        pass
    return None


async def _alert_dlq(msg: OutboxMessage) -> None:
    """Alert when a message hits the dead letter queue."""
    log.error("webhook_dlq",
              msg_id=str(msg.id),
              event_type=msg.event_type,
              aggregate_id=msg.aggregate_id,
              retries=msg.retry_count,
              last_error=msg.last_error)
    # TODO: send Slack alert / PagerDuty when DLQ depth > threshold
