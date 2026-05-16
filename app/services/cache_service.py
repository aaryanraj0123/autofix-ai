"""
AutoFix AI v5.0 — Cache Service
Two-tier: in-process LRU (~100ns) + Redis HASH (~0.5ms).
Redis Pub/Sub invalidation across workers.
Atomic HINCRBY for distributed confidence scoring.
"""
from __future__ import annotations
import json
from dataclasses import dataclass

import structlog
from cachetools import TTLCache
from redis.asyncio import Redis

from app.core.config import settings

log = structlog.get_logger(__name__)

HASH_PREFIX = "fix:"
LOCK_PREFIX = "lock:fix:"
INVAL_CHANNEL = "autofix:cache:invalidate"


@dataclass
class CachedFix:
    fingerprint: str
    patch: str
    confidence: float
    source_layer: str
    success_count: int


class CacheService:
    """
    Two-tier cache:
    - Tier 1: in-process TTLCache (bounded, per-worker, ~100ns)
    - Tier 2: Redis HASH (shared, atomic, ~0.5ms)

    Invalidation: Redis Pub/Sub broadcasts fingerprints to all workers.
    """

    def __init__(self, redis: Redis):
        self._redis = redis
        self._local: TTLCache[str, CachedFix] = TTLCache(
            maxsize=settings.L1_CACHE_SIZE,
            ttl=settings.L1_CACHE_TTL,
        )

    async def get_fix(self, fingerprint: str) -> CachedFix | None:
        """Check L1 (in-process) → L2 (Redis). Populate L1 on Redis hit."""
        # Tier 1: in-process
        if hit := self._local.get(fingerprint):
            return hit

        # Tier 2: Redis HASH
        try:
            raw = await self._redis.hgetall(f"{HASH_PREFIX}{fingerprint}")
            if not raw:
                return None

            fix = CachedFix(
                fingerprint=fingerprint,
                patch=raw.get(b"patch", b"").decode(),
                confidence=float(raw.get(b"confidence", b"0")),
                source_layer=raw.get(b"source_layer", b"unknown").decode(),
                success_count=int(raw.get(b"success_count", b"0")),
            )
            if fix.confidence >= settings.LLM_CONFIDENCE_THRESHOLD:
                self._local[fingerprint] = fix
            return fix
        except Exception as e:
            log.warning("cache_get_failed", fingerprint=fingerprint[:8], error=str(e))
            return None

    async def set_fix(
        self,
        fingerprint: str,
        patch: str,
        confidence: float,
        source_layer: str = "llm",
    ) -> None:
        """Write to Redis HASH + populate L1 cache."""
        try:
            key = f"{HASH_PREFIX}{fingerprint}"
            mapping = {
                "patch": patch,
                "confidence": str(confidence),
                "source_layer": source_layer,
                "success_count": "1",
                "failure_count": "0",
                "last_used": str(int(__import__("time").time())),
            }
            pipe = self._redis.pipeline(transaction=True)
            pipe.hset(key, mapping=mapping)
            pipe.expire(key, settings.CACHE_TTL_SECONDS)
            await pipe.execute()

            # Update L1
            fix = CachedFix(
                fingerprint=fingerprint,
                patch=patch,
                confidence=confidence,
                source_layer=source_layer,
                success_count=1,
            )
            self._local[fingerprint] = fix
        except Exception as e:
            log.error("cache_set_failed", fingerprint=fingerprint[:8], error=str(e))

    async def update_confidence(
        self, fingerprint: str, success: bool, delta: float = 0.01
    ) -> float:
        """Atomically update confidence score using HINCRBYFLOAT."""
        key = f"{HASH_PREFIX}{fingerprint}"
        try:
            count_field = "success_count" if success else "failure_count"
            new_conf = await self._redis.hincrbyfloat(
                key, "confidence", delta if success else -delta
            )
            await self._redis.hincrby(key, count_field, 1)
            # Clamp to [0.0, 1.0]
            new_conf = max(0.0, min(1.0, float(new_conf)))
            if abs(float(new_conf) - (await self._redis.hget(key, "confidence") or 0)) > 0.001:
                await self._redis.hset(key, "confidence", str(new_conf))
            # Invalidate L1
            self._local.pop(fingerprint, None)
            return new_conf
        except Exception as e:
            log.warning("confidence_update_failed", fingerprint=fingerprint[:8], error=str(e))
            return 0.5

    async def invalidate(self, fingerprint: str) -> None:
        """Remove from Redis + broadcast invalidation to all workers."""
        self._local.pop(fingerprint, None)
        try:
            await self._redis.delete(f"{HASH_PREFIX}{fingerprint}")
            await self._redis.publish(INVAL_CHANNEL, fingerprint)
        except Exception as e:
            log.warning("cache_invalidate_failed", error=str(e))

    async def handle_invalidation(self, fingerprint: str) -> None:
        """Called by Pub/Sub subscriber when another worker invalidates."""
        self._local.pop(fingerprint, None)

    async def get_stats(self) -> dict:
        """Return cache statistics."""
        try:
            key_count = 0
            cursor = 0
            while True:
                cursor, keys = await self._redis.scan(cursor, match=f"{HASH_PREFIX}*", count=100)
                key_count += len(keys)
                if cursor == 0:
                    break

            return {
                "l1_size": len(self._local),
                "l1_maxsize": self._local.maxsize,
                "l2_key_count": key_count,
            }
        except Exception:
            return {"l1_size": len(self._local), "l2_key_count": -1}

    async def warmup(self, fingerprints: list[str]) -> int:
        """Pre-warm L1 cache from Redis for a list of fingerprints."""
        warmed = 0
        for fp in fingerprints:
            hit = await self.get_fix(fp)
            if hit:
                warmed += 1
        return warmed
