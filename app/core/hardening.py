"""
AutoFix AI v5.0 — Production Hardening
Circuit breaker, graceful shutdown, connection health, DB timeouts.

Circuit Breaker States:
  CLOSED  → normal operation, requests pass through
  OPEN    → failures exceeded threshold, fast-fail for cooldown period
  HALF_OPEN → cooldown elapsed, probe one request to test recovery

Failure thresholds:
  Anthropic API:  5 failures in 60s → OPEN for 30s
  Local LLM:      3 failures in 30s → OPEN for 15s
  Redis:          3 failures in 10s → OPEN for 5s
"""
from __future__ import annotations
import asyncio
import time
import signal
import weakref
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional
import structlog

log = structlog.get_logger(__name__)


# ── Circuit Breaker ───────────────────────────────────────────────────────────
class CircuitState(Enum):
    CLOSED    = "closed"
    OPEN      = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreakerConfig:
    name: str
    failure_threshold: int   = 5       # failures before OPEN
    success_threshold: int   = 2       # successes in HALF_OPEN → CLOSED
    window_seconds: float    = 60.0    # sliding window for failures
    cooldown_seconds: float  = 30.0    # OPEN duration before HALF_OPEN
    timeout_seconds: float   = 30.0    # per-call timeout


class CircuitBreaker:
    """
    Async circuit breaker that wraps a callable.
    Thread-safe via asyncio locks.
    """

    def __init__(self, config: CircuitBreakerConfig):
        self._cfg   = config
        self._state = CircuitState.CLOSED
        self._failures: deque[float] = deque()   # timestamps of failures
        self._half_open_successes = 0
        self._opened_at: float = 0.0
        self._lock = asyncio.Lock()
        self._total_calls = 0
        self._total_failures = 0
        self._total_rejections = 0

    @property
    def state(self) -> CircuitState:
        return self._state

    @property
    def name(self) -> str:
        return self._cfg.name

    async def call(self, fn: Callable, *args, **kwargs) -> Any:
        """Execute fn through the circuit breaker."""
        async with self._lock:
            await self._maybe_transition()

            if self._state == CircuitState.OPEN:
                self._total_rejections += 1
                raise CircuitOpenError(
                    f"Circuit '{self._cfg.name}' OPEN — "
                    f"cooldown {self._cfg.cooldown_seconds}s, "
                    f"retry after {self._time_until_retry():.1f}s"
                )

        # Execute outside lock
        self._total_calls += 1
        try:
            result = await asyncio.wait_for(
                fn(*args, **kwargs),
                timeout=self._cfg.timeout_seconds,
            )
            await self._on_success()
            return result
        except CircuitOpenError:
            raise
        except Exception as e:
            await self._on_failure(e)
            raise

    async def _on_success(self):
        async with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_successes += 1
                if self._half_open_successes >= self._cfg.success_threshold:
                    self._state = CircuitState.CLOSED
                    self._failures.clear()
                    self._half_open_successes = 0
                    log.info("circuit_closed", circuit=self._cfg.name)

    async def _on_failure(self, exc: Exception):
        async with self._lock:
            now = time.monotonic()
            self._failures.append(now)
            self._total_failures += 1
            # Evict old failures outside window
            cutoff = now - self._cfg.window_seconds
            while self._failures and self._failures[0] < cutoff:
                self._failures.popleft()

            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._opened_at = now
                self._half_open_successes = 0
                log.warning("circuit_reopened", circuit=self._cfg.name,
                            error=str(exc)[:100])
            elif (self._state == CircuitState.CLOSED and
                  len(self._failures) >= self._cfg.failure_threshold):
                self._state = CircuitState.OPEN
                self._opened_at = now
                log.error("circuit_opened", circuit=self._cfg.name,
                          failures=len(self._failures), error=str(exc)[:100])

    async def _maybe_transition(self):
        if (self._state == CircuitState.OPEN and
                time.monotonic() - self._opened_at >= self._cfg.cooldown_seconds):
            self._state = CircuitState.HALF_OPEN
            self._half_open_successes = 0
            log.info("circuit_half_open", circuit=self._cfg.name)

    def _time_until_retry(self) -> float:
        if self._state != CircuitState.OPEN:
            return 0.0
        elapsed = time.monotonic() - self._opened_at
        return max(0.0, self._cfg.cooldown_seconds - elapsed)

    def metrics(self) -> dict:
        return {
            "name": self._cfg.name,
            "state": self._state.value,
            "total_calls": self._total_calls,
            "total_failures": self._total_failures,
            "total_rejections": self._total_rejections,
            "recent_failures": len(self._failures),
            "time_until_retry": self._time_until_retry(),
        }

    async def reset(self):
        """Manual reset (admin action)."""
        async with self._lock:
            self._state = CircuitState.CLOSED
            self._failures.clear()
            self._half_open_successes = 0
            log.info("circuit_reset_manual", circuit=self._cfg.name)


class CircuitOpenError(Exception):
    """Raised when circuit breaker is OPEN and request is rejected."""
    pass


# ── Circuit Breaker Registry ──────────────────────────────────────────────────
class CircuitBreakerRegistry:
    """Global registry of all circuit breakers."""

    _breakers: dict[str, CircuitBreaker] = {}

    @classmethod
    def register(cls, config: CircuitBreakerConfig) -> CircuitBreaker:
        cb = CircuitBreaker(config)
        cls._breakers[config.name] = cb
        return cb

    @classmethod
    def get(cls, name: str) -> CircuitBreaker | None:
        return cls._breakers.get(name)

    @classmethod
    def all_metrics(cls) -> list[dict]:
        return [cb.metrics() for cb in cls._breakers.values()]

    @classmethod
    async def reset_all(cls):
        for cb in cls._breakers.values():
            await cb.reset()


# Pre-configured breakers for known external services
ANTHROPIC_BREAKER = CircuitBreakerRegistry.register(CircuitBreakerConfig(
    name="anthropic_api",
    failure_threshold=5,
    success_threshold=2,
    window_seconds=60.0,
    cooldown_seconds=30.0,
    timeout_seconds=120.0,
))

LOCAL_LLM_BREAKER = CircuitBreakerRegistry.register(CircuitBreakerConfig(
    name="local_llm",
    failure_threshold=3,
    success_threshold=1,
    window_seconds=30.0,
    cooldown_seconds=15.0,
    timeout_seconds=90.0,
))

REDIS_BREAKER = CircuitBreakerRegistry.register(CircuitBreakerConfig(
    name="redis",
    failure_threshold=3,
    success_threshold=2,
    window_seconds=10.0,
    cooldown_seconds=5.0,
    timeout_seconds=3.0,
))


# ── Graceful Shutdown ─────────────────────────────────────────────────────────
class GracefulShutdown:
    """
    Manages graceful shutdown on SIGTERM/SIGINT.
    Drains active SSE connections before closing DB pool.

    Usage:
        shutdown = GracefulShutdown()
        shutdown.install_handlers()
        ...
        async with shutdown.guard():
            # protected async work
    """

    def __init__(self, drain_timeout_s: float = 30.0):
        self._shutting_down = False
        self._active_count = 0
        self._drain_timeout = drain_timeout_s
        self._shutdown_event = asyncio.Event()
        self._active_lock = asyncio.Lock()

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def install_handlers(self):
        """Register SIGTERM/SIGINT handlers."""
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(self._shutdown()))

    async def _shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        log.warning("graceful_shutdown_started", active=self._active_count,
                    drain_timeout=self._drain_timeout)

        # Wait for active connections to drain
        deadline = time.monotonic() + self._drain_timeout
        while self._active_count > 0 and time.monotonic() < deadline:
            log.info("draining", active=self._active_count)
            await asyncio.sleep(0.5)

        if self._active_count > 0:
            log.warning("drain_timeout", still_active=self._active_count)

        self._shutdown_event.set()
        log.info("graceful_shutdown_complete")

    async def acquire(self) -> bool:
        """Return False if shutting down (reject new work)."""
        if self._shutting_down:
            return False
        async with self._active_lock:
            self._active_count += 1
        return True

    async def release(self):
        async with self._active_lock:
            self._active_count = max(0, self._active_count - 1)

    async def wait_for_shutdown(self):
        await self._shutdown_event.wait()

    def metrics(self) -> dict:
        return {
            "shutting_down": self._shutting_down,
            "active_connections": self._active_count,
        }


# Global shutdown manager
shutdown_manager = GracefulShutdown(drain_timeout_s=30.0)


# ── Connection Pool Health ─────────────────────────────────────────────────────
class ConnectionPoolMonitor:
    """
    Monitors SQLAlchemy async connection pool health.
    Exposes metrics for Prometheus.
    """

    def __init__(self, engine):
        self._engine = engine

    def metrics(self) -> dict:
        try:
            pool = self._engine.pool
            return {
                "pool_size": pool.size(),
                "checked_in": pool.checkedin(),
                "checked_out": pool.checkedout(),
                "overflow": pool.overflow(),
                "invalid": pool.status().count("invalid") if hasattr(pool, "status") else 0,
            }
        except Exception as e:
            return {"error": str(e)}

    async def health_check(self) -> bool:
        """Quick liveness check via cheap query."""
        try:
            from sqlalchemy import text
            async with self._engine.connect() as conn:
                await asyncio.wait_for(
                    conn.execute(text("SELECT 1")),
                    timeout=2.0
                )
            return True
        except Exception:
            return False


# ── DB Query Timeout ──────────────────────────────────────────────────────────
DB_STATEMENT_TIMEOUT_MS = 10_000  # 10 seconds max per query

def apply_statement_timeout(session_factory):
    """
    Monkey-patch session factory to set statement_timeout on each new connection.
    This prevents runaway queries from blocking the pool.
    """
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession

    @event.listens_for(session_factory.kw["bind"].sync_engine, "connect")
    def set_timeout(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute(f"SET statement_timeout = {DB_STATEMENT_TIMEOUT_MS}")
        cursor.close()

    return session_factory


# ── Request Size Limiter ──────────────────────────────────────────────────────
MAX_REQUEST_BODY_MB = 4

class RequestSizeLimitMiddleware:
    """Reject requests with body > MAX_REQUEST_BODY_MB before reading."""

    def __init__(self, app, max_mb: float = MAX_REQUEST_BODY_MB):
        self._app = app
        self._max_bytes = int(max_mb * 1024 * 1024)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            content_length = 0
            for name, value in scope.get("headers", []):
                if name == b"content-length":
                    try:
                        content_length = int(value)
                    except ValueError:
                        pass
                    break

            if content_length > self._max_bytes:
                response_body = b'{"detail":"Request body too large"}'
                await send({
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(response_body)).encode()),
                    ],
                })
                await send({"type": "http.response.body", "body": response_body})
                return

        await self._app(scope, receive, send)


# ── API Version Middleware ─────────────────────────────────────────────────────
CURRENT_API_VERSION = "2025-04-30"
SUPPORTED_VERSIONS  = {"2025-04-30", "2024-01-01"}

class APIVersionMiddleware:
    """
    Reads X-API-Version header and routes accordingly.
    Unknown versions get a clear deprecation warning.
    """

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            requested = None
            headers = dict(scope.get("headers", []))
            raw = headers.get(b"x-api-version", b"").decode()
            if raw:
                requested = raw.strip()

            async def send_with_version(message):
                if message["type"] == "http.response.start":
                    hdrs = list(message.get("headers", []))
                    hdrs.append((b"x-api-version", CURRENT_API_VERSION.encode()))
                    if requested and requested not in SUPPORTED_VERSIONS:
                        hdrs.append((b"x-api-version-warning",
                                     f"Version {requested} unsupported; using {CURRENT_API_VERSION}".encode()))
                    message = dict(message, headers=hdrs)
                await send(message)

            await self._app(scope, receive, send_with_version)
        else:
            await self._app(scope, receive, send)
