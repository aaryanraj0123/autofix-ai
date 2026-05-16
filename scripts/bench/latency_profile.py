"""
AutoFix AI v5.0 — Performance Benchmarking Suite
Measures latency distribution for each repair tier under realistic load.

Usage:
    python scripts/bench/latency_profile.py --host localhost:8000 --rps 10 --duration 60s

Output:
    - Latency histogram per tier (P50/P95/P99/P99.9)
    - Cost distribution (LLM vs $0 tiers)
    - Throughput under concurrent load
    - Cache hit ratio over time
    - SSE stream first-event latency
"""
from __future__ import annotations
import argparse
import asyncio
import json
import os
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

log = structlog.get_logger(__name__)

# ── Synthetic test cases (guaranteed tier routing) ────────────────────────────
TIER_TEST_CASES = {
    "rule_engine": [
        # ModuleNotFoundError → always hits RULE-001 (confidence=1.0)
        "Traceback (most recent call last):\n  File 'app.py', line 1\nModuleNotFoundError: No module named 'requests'",
        "Traceback (most recent call last):\n  File 'app.py', line 1\nModuleNotFoundError: No module named 'fastapi'",
        "Traceback (most recent call last):\n  File 'app.py', line 1\nRuntimeError: coroutine 'fetch' was never awaited",
        "Traceback (most recent call last):\n  File 'app.py', line 1\nZeroDivisionError: division by zero",
        "Traceback (most recent call last):\n  File 'x.py', line 1\nTypeError: handle() takes 0 positional arguments but 1 was given",
    ],
    "complex_runtime": [
        # Complex errors that need LLM (if local model running)
        "Traceback (most recent call last):\n  File 'service.py', line 45, in process\n    result = await db.execute(complex_query)\n  File 'db.py', line 12\n    return self._execute()\nAttributeError: 'AsyncSession' object has no attribute '_execute'",
        "Traceback (most recent call last):\n  File 'worker.py', line 89\n    data = pickle.loads(payload)\nUnpicklingError: could not find MARK",
    ],
}

@dataclass
class BenchmarkResult:
    tier: str
    latency_ms: float
    source_layer: str | None
    cost_usd: float
    first_event_ms: float  # time to first SSE event
    status: str
    error: str | None = None


@dataclass
class BenchmarkReport:
    total_requests: int
    successful: int
    failed: int
    duration_s: float
    throughput_rps: float
    # Per-tier stats
    tier_latencies: dict[str, list[float]] = field(default_factory=dict)
    tier_costs: dict[str, list[float]] = field(default_factory=dict)
    tier_counts: dict[str, int] = field(default_factory=dict)
    # Overall latency distribution
    p50_ms: float = 0
    p95_ms: float = 0
    p99_ms: float = 0
    p999_ms: float = 0
    # Cache hit rate
    cache_hit_rate: float = 0
    # SSE first-event latency
    sse_first_event_p50: float = 0
    sse_first_event_p95: float = 0
    # Cost breakdown
    total_cost_usd: float = 0
    free_fix_pct: float = 0


class LatencyProfiler:
    """
    Measures AutoFix AI repair latency under realistic concurrent load.
    Sends requests in controlled bursts and measures end-to-end SSE latency.
    """

    def __init__(self, host: str, api_key: str, concurrency: int = 10):
        self.base_url = f"http://{host}" if not host.startswith("http") else host
        self.api_key = api_key
        self.concurrency = concurrency
        self._semaphore = asyncio.Semaphore(concurrency)
        self._results: list[BenchmarkResult] = []

    async def run(
        self,
        duration_s: int = 60,
        target_rps: float = 5.0,
        test_set: str = "rule_engine",
    ) -> BenchmarkReport:
        """Run benchmark for specified duration at target RPS."""
        test_cases = TIER_TEST_CASES.get(test_set, TIER_TEST_CASES["rule_engine"])
        log.info("bench_starting", duration_s=duration_s, target_rps=target_rps,
                 test_set=test_set, concurrency=self.concurrency)

        start_time = time.perf_counter()
        end_time = start_time + duration_s
        request_interval = 1.0 / target_rps
        tasks = []
        request_count = 0

        while time.perf_counter() < end_time:
            traceback = test_cases[request_count % len(test_cases)]
            task = asyncio.create_task(self._bench_request(traceback, test_set))
            tasks.append(task)
            request_count += 1
            await asyncio.sleep(request_interval)

        await asyncio.gather(*tasks, return_exceptions=True)
        elapsed = time.perf_counter() - start_time

        return self._compute_report(elapsed)

    async def _bench_request(self, traceback: str, tier_label: str) -> BenchmarkResult:
        """Send a single repair request and measure latency."""
        async with self._semaphore:
            start_ms = time.perf_counter() * 1000
            first_event_ms = 0.0
            events: list[dict] = []
            final: dict | None = None

            try:
                async with httpx.AsyncClient(timeout=60) as client:
                    async with client.stream(
                        "POST",
                        f"{self.base_url}/api/v1/repairs",
                        headers={
                            "X-API-Key": self.api_key,
                            "Content-Type": "application/json",
                        },
                        json={"traceback": traceback, "validation_level": "basic"},
                    ) as resp:
                        buf = ""
                        async for chunk in resp.aiter_text():
                            if not first_event_ms and chunk.strip():
                                first_event_ms = time.perf_counter() * 1000 - start_ms
                            buf += chunk
                            parts = buf.split("\n\n")
                            buf = parts.pop()
                            for part in parts:
                                data = next((l for l in part.split("\n") if l.startswith("data:")), None)
                                if data:
                                    try:
                                        evt = json.loads(data[5:])
                                        events.append(evt)
                                        if evt.get("event") == "REPAIR_COMPLETE":
                                            final = evt
                                    except json.JSONDecodeError:
                                        pass

                elapsed_ms = time.perf_counter() * 1000 - start_ms

                result = BenchmarkResult(
                    tier=tier_label,
                    latency_ms=elapsed_ms,
                    source_layer=final.get("source_layer") if final else None,
                    cost_usd=float(final.get("llm_cost_usd", 0)) if final else 0.0,
                    first_event_ms=first_event_ms,
                    status=final.get("status", "failed") if final else "failed",
                )
                self._results.append(result)
                return result

            except Exception as e:
                elapsed_ms = time.perf_counter() * 1000 - start_ms
                result = BenchmarkResult(
                    tier=tier_label,
                    latency_ms=elapsed_ms,
                    source_layer=None,
                    cost_usd=0.0,
                    first_event_ms=0.0,
                    status="error",
                    error=str(e),
                )
                self._results.append(result)
                return result

    def _compute_report(self, elapsed_s: float) -> BenchmarkReport:
        results = self._results
        successful = [r for r in results if r.status in ("fixed", "failed")]
        failed     = [r for r in results if r.status == "error"]

        all_latencies = sorted(r.latency_ms for r in successful)
        n = len(all_latencies)

        def pct(lst, p):
            if not lst: return 0.0
            idx = max(0, min(len(lst)-1, int(len(lst) * p / 100)))
            return lst[idx]

        # Group by actual source_layer
        tier_latencies: dict[str, list[float]] = defaultdict(list)
        tier_costs: dict[str, list[float]] = defaultdict(list)
        for r in successful:
            layer = r.source_layer or "unknown"
            tier_latencies[layer].append(r.latency_ms)
            tier_costs[layer].append(r.cost_usd)

        sse_latencies = sorted(r.first_event_ms for r in successful if r.first_event_ms > 0)

        total_cost = sum(r.cost_usd for r in results)
        free_fixes = [r for r in successful if r.cost_usd == 0.0]
        free_pct   = len(free_fixes) / len(successful) if successful else 0.0

        cache_hits = [r for r in successful if r.source_layer in ("rule", "l1_cache", "vector_cache")]
        cache_rate = len(cache_hits) / len(successful) if successful else 0.0

        return BenchmarkReport(
            total_requests=len(results),
            successful=len(successful),
            failed=len(failed),
            duration_s=elapsed_s,
            throughput_rps=len(results) / elapsed_s,
            tier_latencies=dict(tier_latencies),
            tier_costs=dict(tier_costs),
            tier_counts={k: len(v) for k, v in tier_latencies.items()},
            p50_ms=pct(all_latencies, 50),
            p95_ms=pct(all_latencies, 95),
            p99_ms=pct(all_latencies, 99),
            p999_ms=pct(all_latencies, 99.9),
            cache_hit_rate=cache_rate,
            sse_first_event_p50=pct(sse_latencies, 50),
            sse_first_event_p95=pct(sse_latencies, 95),
            total_cost_usd=total_cost,
            free_fix_pct=free_pct,
        )


def print_report(r: BenchmarkReport) -> None:
    TIER_COLORS = {
        "rule": "🟢",
        "l1_cache": "🔵",
        "vector_cache": "🟣",
        "local_llm": "🟡",
        "anthropic_llm": "🔴",
        "unknown": "⚪",
    }

    print("\n" + "═" * 68)
    print("  AutoFix AI v5.0 — Latency Benchmark Report")
    print("═" * 68)
    print(f"  Duration:       {r.duration_s:.1f}s")
    print(f"  Total requests: {r.total_requests}")
    print(f"  Successful:     {r.successful}")
    print(f"  Failed/error:   {r.failed}")
    print(f"  Throughput:     {r.throughput_rps:.1f} req/s")
    print()
    print("  End-to-end latency (all tiers):")
    print(f"    P50:   {r.p50_ms:>8.1f}ms")
    print(f"    P95:   {r.p95_ms:>8.1f}ms")
    print(f"    P99:   {r.p99_ms:>8.1f}ms")
    print(f"    P99.9: {r.p999_ms:>8.1f}ms")
    print()
    print("  SSE first-event latency (time to first response byte):")
    print(f"    P50:   {r.sse_first_event_p50:>8.1f}ms")
    print(f"    P95:   {r.sse_first_event_p95:>8.1f}ms")
    print()
    print("  Per-tier breakdown:")
    print(f"  {'Tier':<22} {'Count':>6} {'P50ms':>8} {'P95ms':>8} {'$/fix':>8}")
    print(f"  {'-'*54}")
    for tier in ["rule", "l1_cache", "vector_cache", "local_llm", "anthropic_llm", "unknown"]:
        if tier not in r.tier_counts:
            continue
        lats = sorted(r.tier_latencies.get(tier, [0]))
        costs = r.tier_costs.get(tier, [0])
        count = r.tier_counts[tier]
        p50 = lats[int(len(lats) * 0.50)] if lats else 0
        p95 = lats[int(len(lats) * 0.95)] if lats else 0
        avg_cost = sum(costs) / len(costs) if costs else 0
        icon = TIER_COLORS.get(tier, "⚪")
        print(f"  {icon} {tier:<20} {count:>6} {p50:>8.1f} {p95:>8.1f} ${avg_cost:>7.4f}")
    print()
    print(f"  Cache hit rate:   {r.cache_hit_rate:.1%} (rule + L1 + vector)")
    print(f"  Free fix rate:    {r.free_fix_pct:.1%} ($0 cost)")
    print(f"  Total LLM spend:  ${r.total_cost_usd:.4f}")
    print(f"  Cost/1000 fixes:  ${r.total_cost_usd / max(r.successful, 1) * 1000:.2f}")
    print("═" * 68)


async def main() -> None:
    parser = argparse.ArgumentParser(description="AutoFix AI latency profiler")
    parser.add_argument("--host",        default="localhost:8000", help="API host:port")
    parser.add_argument("--api-key",     default=os.environ.get("AUTOFIX_API_KEY", ""))
    parser.add_argument("--duration",    type=int, default=30, help="Benchmark duration in seconds")
    parser.add_argument("--rps",         type=float, default=5.0, help="Target requests per second")
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--test-set",    choices=["rule_engine", "complex_runtime", "mixed"],
                        default="rule_engine")
    parser.add_argument("--output",      help="Output JSON file for results")
    args = parser.parse_args()

    profiler = LatencyProfiler(args.host, args.api_key, args.concurrency)

    print(f"Running benchmark: {args.rps} RPS × {args.duration}s vs {args.host}")
    print(f"Test set: {args.test_set} | Concurrency: {args.concurrency}")

    report = await profiler.run(args.duration, args.rps, args.test_set)
    print_report(report)

    if args.output:
        with open(args.output, "w") as f:
            json.dump({
                "total": report.total_requests,
                "throughput_rps": report.throughput_rps,
                "p50_ms": report.p50_ms,
                "p95_ms": report.p95_ms,
                "p99_ms": report.p99_ms,
                "cache_hit_rate": report.cache_hit_rate,
                "free_fix_pct": report.free_fix_pct,
                "total_cost_usd": report.total_cost_usd,
                "tier_counts": report.tier_counts,
            }, f, indent=2)
        print(f"\n✓ Results saved to {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
