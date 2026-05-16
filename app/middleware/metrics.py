"""
AutoFix AI v5.0 — Prometheus Metrics
Custom metrics for repair pipeline observability.
"""
from __future__ import annotations
from prometheus_client import Counter, Gauge, Histogram, Info

# ── Repair Pipeline ────────────────────────────────────────────────────────────
REPAIRS_TOTAL = Counter(
    "autofix_repairs_total",
    "Total repair requests",
    ["status", "source_layer", "error_category"],
)
REPAIR_DURATION = Histogram(
    "autofix_repair_duration_seconds",
    "End-to-end repair duration",
    ["source_layer"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120],
)
LLM_COST_TOTAL = Counter(
    "autofix_llm_cost_usd_total",
    "Cumulative LLM spend in USD",
    ["model"],
)
LLM_TOKENS_TOTAL = Counter(
    "autofix_llm_tokens_total",
    "Cumulative LLM tokens",
    ["model", "direction"],  # direction: input | output
)

# ── Cache ──────────────────────────────────────────────────────────────────────
CACHE_HITS = Counter(
    "autofix_cache_hits_total",
    "Cache hit counter",
    ["tier"],  # tier: l1 | l2
)
CACHE_MISSES = Counter(
    "autofix_cache_misses_total",
    "Cache miss counter",
    ["tier"],
)
CACHE_SIZE_L1 = Gauge(
    "autofix_cache_l1_size",
    "Current L1 cache entry count",
)

# ── Rule Engine ───────────────────────────────────────────────────────────────
RULE_HITS = Counter(
    "autofix_rule_hits_total",
    "Rule engine hit counter",
    ["rule_id"],
)

# ── Memory / Second Brain ─────────────────────────────────────────────────────
MEMORY_ENTRIES = Gauge(
    "autofix_memory_entries_total",
    "Total Second Brain entries",
    ["tier"],  # tier: org | global
)
VECTOR_SEARCH_DURATION = Histogram(
    "autofix_vector_search_duration_seconds",
    "pgvector ANN search latency",
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25],
)

# ── SSE Streams ───────────────────────────────────────────────────────────────
SSE_CONNECTIONS_ACTIVE = Gauge(
    "autofix_sse_connections_active",
    "Active Server-Sent Events streams",
)

# ── System Info ───────────────────────────────────────────────────────────────
APP_INFO = Info(
    "autofix_app",
    "AutoFix AI application metadata",
)

def register_app_info(version: str, environment: str) -> None:
    APP_INFO.info({
        "version": version,
        "environment": environment,
        "has_local_llm": "true",
        "rust_core": "true",
    })


# ── Helper decorators ──────────────────────────────────────────────────────────
def track_repair(status: str, source_layer: str, error_category: str, elapsed_s: float) -> None:
    REPAIRS_TOTAL.labels(
        status=status,
        source_layer=source_layer or "unknown",
        error_category=error_category or "unknown",
    ).inc()
    if source_layer:
        REPAIR_DURATION.labels(source_layer=source_layer).observe(elapsed_s)


def track_llm_cost(model: str, cost_usd: float, input_tokens: int, output_tokens: int) -> None:
    if cost_usd > 0:
        LLM_COST_TOTAL.labels(model=model).inc(cost_usd)
    LLM_TOKENS_TOTAL.labels(model=model, direction="input").inc(input_tokens)
    LLM_TOKENS_TOTAL.labels(model=model, direction="output").inc(output_tokens)


def track_cache(tier: str, hit: bool) -> None:
    if hit:
        CACHE_HITS.labels(tier=tier).inc()
    else:
        CACHE_MISSES.labels(tier=tier).inc()
