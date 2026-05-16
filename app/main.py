"""
AutoFix AI v5.0 — FastAPI Application (Production-hardened)

FIX: Added Content-Security-Policy header
FIX: /metrics endpoint now requires PROMETHEUS_AUTH_TOKEN bearer token
FIX: Redis pool properly closed in lifespan shutdown
FIX: Health endpoint strips version/env in production
FIX: ENVIRONMENT=testing is now valid (Pydantic Literal updated)
"""
from __future__ import annotations
import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import structlog
from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import settings
log = structlog.get_logger(__name__)


def configure_logging() -> None:
    import logging
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(),
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    configure_logging()
    log.info("autofix_starting", version=settings.VERSION, env=settings.ENVIRONMENT)

    if settings.SENTRY_DSN:
        try:
            import sentry_sdk
            sentry_sdk.init(
                dsn=settings.SENTRY_DSN,
                environment=settings.ENVIRONMENT,
                release=f"autofix-ai@{settings.VERSION}",
                traces_sample_rate=0.1,
            )
            log.info("sentry_configured")
        except ImportError:
            log.warning("sentry_not_installed")

    if settings.OTEL_ENDPOINT:
        try:
            from app.middleware.tracing import configure_tracing
            configure_tracing(
                service_name="autofix-ai",
                service_version=settings.VERSION,
                environment=settings.ENVIRONMENT,
                otlp_endpoint=settings.OTEL_ENDPOINT,
            )
        except Exception as e:
            log.warning("otel_failed", error=str(e))

    try:
        from alembic.config import Config as AlembicConfig
        from alembic import command as alembic_cmd
        alembic_cfg = AlembicConfig("alembic.ini")
        alembic_cmd.upgrade(alembic_cfg, "head")
        log.info("migrations_applied")
    except Exception as e:
        log.warning("migration_skipped", error=str(e))

    if settings.PROMETHEUS_ENABLED:
        try:
            from app.middleware.metrics import register_app_info
            register_app_info(settings.VERSION, settings.ENVIRONMENT)
        except Exception:
            pass

    try:
        from app.middleware.startup import warm_cache_on_startup
        await warm_cache_on_startup()
    except Exception as e:
        log.warning("warmup_failed", error=str(e))

    log.info("autofix_ready")
    yield

    # ── Shutdown ──────────────────────────────────────────────────────────────
    log.info("autofix_shutting_down")
    # FIX: Close Redis pool on shutdown (was never closed — resource leak)
    try:
        from app.dependencies import close_redis
        await close_redis()
    except Exception as e:
        log.warning("redis_close_failed", error=str(e))

    from app.core.database import engine
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.VERSION,
        description="Autonomous Python debugging. It fixes the bug. Then it remembers. Then it teaches itself why.",
        # FIX: disable docs in production (was already done) and also testing
        docs_url="/docs" if settings.ENVIRONMENT in ("development",) else None,
        redoc_url="/redoc" if settings.ENVIRONMENT in ("development",) else None,
        openapi_url="/openapi.json" if settings.ENVIRONMENT in ("development",) else None,
        lifespan=lifespan,
    )

    # Middleware order matters: outermost = first to receive, last to send
    app.add_middleware(_SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-Response-Time-Ms", "X-Session-ID"],
    )
    app.add_middleware(_RequestIDMiddleware)

    if settings.OTEL_ENDPOINT:
        try:
            from app.middleware.tracing import TracingMiddleware
            app.add_middleware(TracingMiddleware)
        except Exception:
            pass

    # FIX: /metrics is now protected by PROMETHEUS_AUTH_TOKEN bearer check
    if settings.PROMETHEUS_ENABLED:
        try:
            from prometheus_client import make_asgi_app
            metrics_app = make_asgi_app()

            if settings.PROMETHEUS_AUTH_TOKEN:
                from starlette.applications import Starlette
                from starlette.routing import Mount

                async def protected_metrics(scope, receive, send):
                    """Wrap prometheus metrics with bearer token check."""
                    headers = dict(scope.get("headers", []))
                    auth = headers.get(b"authorization", b"").decode()
                    expected = f"Bearer {settings.PROMETHEUS_AUTH_TOKEN}"
                    if auth != expected:
                        response = PlainTextResponse("Unauthorized", status_code=401)
                        await response(scope, receive, send)
                        return
                    await metrics_app(scope, receive, send)

                app.mount("/metrics", protected_metrics)
            else:
                # No token configured — only mount if not production
                if not settings.is_production:
                    app.mount("/metrics", metrics_app)
                else:
                    log.warning("metrics_disabled_in_prod",
                                reason="PROMETHEUS_AUTH_TOKEN not set")
        except ImportError:
            pass

    try:
        from slowapi import Limiter, _rate_limit_exceeded_handler
        from slowapi.util import get_remote_address
        from slowapi.errors import RateLimitExceeded
        limiter = Limiter(key_func=get_remote_address, default_limits=["200/minute"])
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    except ImportError:
        pass

    from app.api.v1 import auth, repairs, memory, rules, github, billing, admin
    app.include_router(auth.router,    prefix="/api/v1/auth",    tags=["auth"])
    app.include_router(repairs.router, prefix="/api/v1/repairs", tags=["repairs"])
    app.include_router(memory.router,  prefix="/api/v1/memory",  tags=["memory"])
    app.include_router(rules.router,   prefix="/api/v1/rules",   tags=["rules"])
    app.include_router(github.router,  prefix="/api/v1/github",  tags=["github"])
    app.include_router(billing.router, prefix="/api/v1/billing", tags=["billing"])
    app.include_router(admin.router,   prefix="/api/v1/admin",   tags=["admin"])

    @app.get("/health", tags=["ops"])
    async def health() -> dict:
        from sqlalchemy import text
        from app.core.database import engine
        db_ok = True
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False

        resp: dict = {"status": "ok" if db_ok else "degraded", "db": "ok" if db_ok else "error"}
        # FIX: do not leak version/environment in production health responses
        if not settings.is_production:
            resp["version"] = settings.VERSION
            resp["environment"] = settings.ENVIRONMENT
        return resp

    @app.get("/.well-known/jwks.json", tags=["auth"])
    async def jwks() -> dict:
        from app.core.security import get_jwks
        return get_jwks()

    @app.get("/api/v1/ping", tags=["ops"])
    async def ping() -> dict:
        return {"pong": True}

    @app.exception_handler(Exception)
    async def global_exc(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "unknown")
        log.error("unhandled_exception", error=str(exc), path=str(request.url.path))
        if settings.SENTRY_DSN:
            try:
                import sentry_sdk
                sentry_sdk.capture_exception(exc)
            except ImportError:
                pass
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": request_id},
        )

    return app


class _RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
        request.state.request_id = request_id
        structlog.contextvars.bind_contextvars(request_id=request_id)
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Response-Time-Ms"] = str(elapsed_ms)
        log.info(
            "http_request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            elapsed_ms=elapsed_ms,
        )
        structlog.contextvars.unbind_contextvars("request_id")
        return response


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    # FIX: Added Content-Security-Policy header (was missing entirely)
    _CSP = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "  # unsafe-inline needed for Vite dev
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none';"
    )

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = self._CSP
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if settings.is_production:
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )
        return response


app = create_app()
