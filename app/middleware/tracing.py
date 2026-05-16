"""
AutoFix AI v5.0 — OpenTelemetry Distributed Tracing
Instruments every repair tier with OTLP spans.
Compatible with Jaeger, Honeycomb, Grafana Tempo, DataDog.

Spans created:
  autofix.repair              (root span — full pipeline)
  autofix.fingerprint         (traceback parsing + hashing)
  autofix.rule_engine         (YAML rule evaluation)
  autofix.cache.l1            (in-process LRU lookup)
  autofix.cache.l2            (Redis HASH lookup)
  autofix.vector_search       (pgvector ANN query)
  autofix.llm.local           (llama.cpp inference)
  autofix.llm.anthropic       (Claude API call)
  autofix.sandbox.validate    (gVisor code execution)
  autofix.memory.upsert       (Second Brain write)
  autofix.wiki.generate       (auto wiki page creation)
"""
from __future__ import annotations
import time
from contextlib import asynccontextmanager, contextmanager
from functools import wraps
from typing import Any, AsyncGenerator, Callable, Generator

import structlog

log = structlog.get_logger(__name__)

# ── Optional OTel import (graceful no-op if not installed) ───────────────────
try:
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
    from opentelemetry.semconv.trace import SpanAttributes
    OTEL_AVAILABLE = True
except ImportError:
    OTEL_AVAILABLE = False
    trace = None  # type: ignore

_tracer = None
_NOOP = True  # becomes False when OTel is configured


def configure_tracing(
    service_name: str = "autofix-ai",
    service_version: str = "5.0.0",
    environment: str = "development",
    otlp_endpoint: str = "",
) -> None:
    """Call once at app startup to configure OTel tracing."""
    global _tracer, _NOOP

    if not OTEL_AVAILABLE:
        log.warning("otel_not_installed",
                    hint="pip install opentelemetry-sdk opentelemetry-exporter-otlp")
        return

    resource = Resource.create({
        "service.name":    service_name,
        "service.version": service_version,
        "deployment.environment": environment,
    })

    provider = TracerProvider(resource=resource)

    if otlp_endpoint:
        exporter = OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        log.info("otel_configured", endpoint=otlp_endpoint)
    elif environment == "development":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        log.info("otel_console_mode")

    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer(service_name, service_version)
    _NOOP = False

    # Auto-instrument FastAPI, httpx, SQLAlchemy
    try:
        FastAPIInstrumentor().instrument()
        HTTPXClientInstrumentor().instrument()
        SQLAlchemyInstrumentor().instrument()
        log.info("otel_auto_instrumentation_done")
    except Exception as e:
        log.warning("otel_auto_instrument_failed", error=str(e))


# ── Span context managers ─────────────────────────────────────────────────────
@contextmanager
def span(name: str, **attributes) -> Generator:
    """Sync span context manager. No-op when OTel not configured."""
    if _NOOP or not OTEL_AVAILABLE or _tracer is None:
        yield _NoopSpan()
        return
    with _tracer.start_as_current_span(name) as s:
        for k, v in attributes.items():
            s.set_attribute(k, str(v))
        try:
            yield s
        except Exception as e:
            s.record_exception(e)
            s.set_status(trace.StatusCode.ERROR, str(e))
            raise


@asynccontextmanager
async def aspan(name: str, **attributes) -> AsyncGenerator:
    """Async span context manager."""
    if _NOOP or not OTEL_AVAILABLE or _tracer is None:
        yield _NoopSpan()
        return
    with _tracer.start_as_current_span(name) as s:
        for k, v in attributes.items():
            s.set_attribute(k, str(v))
        try:
            yield s
        except Exception as e:
            s.record_exception(e)
            s.set_status(trace.StatusCode.ERROR, str(e))
            raise


class _NoopSpan:
    """No-op span for when OTel is disabled."""
    def set_attribute(self, key: str, value: Any) -> None: pass
    def record_exception(self, exc: Exception) -> None: pass
    def add_event(self, name: str, **attrs) -> None: pass
    def set_status(self, *args) -> None: pass


# ── Decorators ────────────────────────────────────────────────────────────────
def traced(span_name: str | None = None, **default_attrs):
    """Decorator that wraps an async function in a span."""
    def decorator(func: Callable) -> Callable:
        name = span_name or f"autofix.{func.__name__}"

        @wraps(func)
        async def wrapper(*args, **kwargs):
            async with aspan(name, **default_attrs) as s:
                result = await func(*args, **kwargs)
                return result
        return wrapper
    return decorator


# ── AutoFix-specific span helpers ─────────────────────────────────────────────
def repair_span(session_id: str, org_id: str | None = None):
    """Root span for a full repair pipeline execution."""
    return aspan(
        "autofix.repair",
        **{
            "autofix.session_id": session_id[:16],
            "autofix.org_id": org_id or "anonymous",
        }
    )


def fingerprint_span(traceback_len: int):
    """Span for fingerprint computation."""
    return aspan("autofix.fingerprint", **{"autofix.traceback_len": str(traceback_len)})


def rule_engine_span():
    """Span for rule engine evaluation."""
    return aspan("autofix.rule_engine")


def cache_span(tier: str, fingerprint: str):
    """Span for cache lookup."""
    return aspan(f"autofix.cache.{tier}", **{"autofix.fingerprint_prefix": fingerprint[:8]})


def vector_search_span(k: int, threshold: float):
    """Span for pgvector ANN search."""
    return aspan("autofix.vector_search", **{
        "autofix.k": str(k),
        "autofix.threshold": str(threshold),
    })


def llm_span(backend: str, model: str, iteration: int):
    """Span for LLM inference."""
    return aspan(f"autofix.llm.{backend}", **{
        "autofix.model": model,
        "autofix.iteration": str(iteration),
    })


def sandbox_span(level: str):
    """Span for sandbox validation."""
    return aspan("autofix.sandbox.validate", **{"autofix.validation_level": level})


def memory_upsert_span(source_layer: str):
    """Span for Second Brain write."""
    return aspan("autofix.memory.upsert", **{"autofix.source_layer": source_layer})


# ── Middleware (adds trace IDs to response headers) ───────────────────────────
class TracingMiddleware:
    """Injects trace ID into response headers for correlation."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_trace_id(message):
            if message["type"] == "http.response.start" and not _NOOP and OTEL_AVAILABLE:
                try:
                    current = trace.get_current_span()
                    ctx = current.get_span_context()
                    if ctx and ctx.is_valid:
                        trace_id = format(ctx.trace_id, "032x")
                        headers = list(message.get("headers", []))
                        headers.append((b"x-trace-id", trace_id.encode()))
                        message = dict(message, headers=headers)
                except Exception:
                    pass
            await send(message)

        await self.app(scope, receive, send_with_trace_id)


# ── Metrics bridge (OTel → Prometheus) ───────────────────────────────────────
class MetricsBridge:
    """Converts OTel span data to Prometheus counters/histograms."""

    @staticmethod
    def record_repair(
        source_layer: str,
        status: str,
        elapsed_ms: float,
        cost_usd: float,
        error_category: str,
    ) -> None:
        try:
            from app.middleware.metrics import (
                track_repair, REPAIR_DURATION
            )
            track_repair(status, source_layer, error_category, elapsed_ms / 1000)
        except ImportError:
            pass

    @staticmethod
    def record_llm(
        model: str,
        cost_usd: float,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        try:
            from app.middleware.metrics import track_llm_cost
            track_llm_cost(model, cost_usd, input_tokens, output_tokens)
        except ImportError:
            pass

    @staticmethod
    def record_cache(tier: str, hit: bool) -> None:
        try:
            from app.middleware.metrics import track_cache
            track_cache(tier, hit)
        except ImportError:
            pass
