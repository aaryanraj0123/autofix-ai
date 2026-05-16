"""
AutoFix AI v5.0 — Redis Lua Token Bucket Rate Limiter
Per-org rate limiting using atomic Redis Lua scripts.
Prevents a single org from consuming all capacity.

Algorithm: Token bucket
  - Each org has a bucket with capacity = plan limit / minute
  - Tokens refill continuously at rate = capacity / 60s
  - Each request consumes 1 token
  - If bucket empty → 429 Too Many Requests

Lua script ensures atomicity (no race conditions across workers).
"""
from __future__ import annotations
import time
from dataclasses import dataclass
from typing import Optional

import structlog

log = structlog.get_logger(__name__)

# Lua script for atomic token bucket check-and-consume
# Returns [allowed, remaining, reset_ms]
_RATE_LIMIT_LUA = """
local key        = KEYS[1]
local capacity   = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])  -- tokens per second
local now        = tonumber(ARGV[3])   -- current unix ms

local data = redis.call('HMGET', key, 'tokens', 'last_refill')
local tokens      = tonumber(data[1]) or capacity
local last_refill = tonumber(data[2]) or now

-- Refill based on elapsed time
local elapsed = (now - last_refill) / 1000.0
local new_tokens = math.min(capacity, tokens + elapsed * refill_rate)

if new_tokens >= 1.0 then
    new_tokens = new_tokens - 1.0
    local reset_ms = math.floor((capacity - new_tokens) / refill_rate * 1000)
    redis.call('HMSET', key, 'tokens', new_tokens, 'last_refill', now)
    redis.call('EXPIRE', key, 120)
    return {1, math.floor(new_tokens), reset_ms}
else
    local wait_ms = math.floor((1.0 - new_tokens) / refill_rate * 1000)
    redis.call('HMSET', key, 'tokens', new_tokens, 'last_refill', now)
    redis.call('EXPIRE', key, 120)
    return {0, 0, wait_ms}
end
"""

# Plan capacities (repairs per minute)
PLAN_LIMITS: dict[str, int] = {
    "free":       2,    # 2/min (50/month safety valve)
    "indie":      10,   # 10/min
    "team":       50,   # 50/min
    "enterprise": 200,  # 200/min
}


@dataclass
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after_ms: int
    org_id: str
    plan: str


class OrgRateLimiter:
    """
    Per-org token bucket rate limiter backed by Redis.
    Thread-safe via atomic Lua script.
    """

    def __init__(self, redis):
        self._redis = redis
        self._script = None

    async def _get_script(self):
        """Load and cache the Lua script SHA."""
        if self._script is None:
            self._script = self._redis.register_script(_RATE_LIMIT_LUA)
        return self._script

    async def check(self, org_id: str, plan: str = "free") -> RateLimitResult:
        """
        Check if this org can make a repair request.
        Returns RateLimitResult with allowed=True if within limits.
        """
        capacity = PLAN_LIMITS.get(plan, PLAN_LIMITS["free"])
        refill_rate = capacity / 60.0  # tokens per second
        key = f"ratelimit:org:{org_id}"
        now_ms = int(time.time() * 1000)

        try:
            script = await self._get_script()
            result = await script(
                keys=[key],
                args=[capacity, refill_rate, now_ms],
            )
            allowed, remaining, retry_after = result
            return RateLimitResult(
                allowed=bool(allowed),
                remaining=int(remaining),
                retry_after_ms=int(retry_after),
                org_id=org_id,
                plan=plan,
            )
        except Exception as e:
            log.warning("rate_limit_check_failed", org_id=org_id[:8], error=str(e))
            # Fail open — allow request but log
            return RateLimitResult(
                allowed=True, remaining=-1, retry_after_ms=0,
                org_id=org_id, plan=plan
            )

    async def get_status(self, org_id: str, plan: str = "free") -> dict:
        """Get current rate limit status without consuming a token."""
        key = f"ratelimit:org:{org_id}"
        try:
            data = await self._redis.hmget(key, "tokens", "last_refill")
            capacity = PLAN_LIMITS.get(plan, PLAN_LIMITS["free"])
            tokens = float(data[0]) if data[0] else float(capacity)
            return {
                "org_id": org_id,
                "plan": plan,
                "capacity": capacity,
                "remaining": int(tokens),
                "limit_per_minute": capacity,
            }
        except Exception:
            return {"org_id": org_id, "plan": plan, "error": "unavailable"}

    async def reset(self, org_id: str) -> bool:
        """Reset rate limit for an org (admin action)."""
        key = f"ratelimit:org:{org_id}"
        try:
            await self._redis.delete(key)
            log.info("rate_limit_reset", org_id=org_id[:8])
            return True
        except Exception:
            return False


class RateLimitMiddleware:
    """
    FastAPI middleware that enforces per-org rate limits.
    Injects X-RateLimit-* headers into every response.
    """

    def __init__(self, app, limiter: Optional[OrgRateLimiter] = None):
        self._app = app
        self._limiter = limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/v1/repairs"):
            await self._app(scope, receive, send)
            return

        if self._limiter is None:
            await self._app(scope, receive, send)
            return

        # Extract org from request state (set by auth middleware)
        org_id = scope.get("state", {}).get("org_id")
        plan   = scope.get("state", {}).get("plan", "free")

        if not org_id:
            await self._app(scope, receive, send)
            return

        result = await self._limiter.check(org_id, plan)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend([
                    (b"x-ratelimit-limit",     str(PLAN_LIMITS.get(plan, 2)).encode()),
                    (b"x-ratelimit-remaining", str(result.remaining).encode()),
                    (b"x-ratelimit-reset",     str(result.retry_after_ms // 1000).encode()),
                ])
                message = dict(message, headers=headers)
            await send(message)

        if not result.allowed:
            retry_s = result.retry_after_ms / 1000
            body = json.dumps({
                "detail": "Rate limit exceeded",
                "retry_after_seconds": round(retry_s, 2),
                "plan": plan,
                "upgrade": "https://app.autofix.ai/billing",
            }).encode()
            await send_with_headers({
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", str(int(retry_s) + 1).encode()),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return

        await self._app(scope, receive, send_with_headers)


import json  # needed for RateLimitMiddleware
