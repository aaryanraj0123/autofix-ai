"""
AutoFix AI v5.0 — Infrastructure Health Check Script
Checks all services: DB, Redis, llama.cpp, Celery workers, pgvector, embeddings.
Run before a demo or deployment to catch issues.

Usage:
    python scripts/health_check.py
    python scripts/health_check.py --json
    python scripts/health_check.py --fail-fast
"""
from __future__ import annotations
import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class CheckResult:
    name: str
    status: str   # ok | warn | error | skip
    message: str
    elapsed_ms: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


async def check_api(base_url: str) -> CheckResult:
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(f"{base_url}/health")
            elapsed = (time.perf_counter() - start) * 1000
            if resp.status_code == 200:
                data = resp.json()
                return CheckResult("api", "ok",
                                   f"version={data.get('version')} db={data.get('db')}",
                                   elapsed, data)
            return CheckResult("api", "error", f"HTTP {resp.status_code}", elapsed)
    except Exception as e:
        return CheckResult("api", "error", str(e), (time.perf_counter() - start) * 1000)


async def check_postgres(db_url: str) -> CheckResult:
    start = time.perf_counter()
    try:
        import asyncpg
        conn = await asyncio.wait_for(
            asyncpg.connect(db_url.replace("+asyncpg", "").replace("postgresql", "postgresql")),
            timeout=5
        )
        version = await conn.fetchval("SELECT version()")
        has_pgvector = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname='vector')"
        )
        count = await conn.fetchval("SELECT count(*) FROM memory_entries")
        await conn.close()
        elapsed = (time.perf_counter() - start) * 1000
        status = "ok" if has_pgvector else "warn"
        msg = f"pgvector={'yes' if has_pgvector else 'NO'} memory_entries={count}"
        return CheckResult("postgres", status, msg, elapsed,
                           {"version": str(version)[:50], "pgvector": has_pgvector})
    except ImportError:
        return CheckResult("postgres", "skip", "asyncpg not installed")
    except Exception as e:
        return CheckResult("postgres", "error", str(e)[:100],
                           (time.perf_counter() - start) * 1000)


async def check_redis(redis_url: str) -> CheckResult:
    start = time.perf_counter()
    try:
        import redis.asyncio as aredis
        r = aredis.from_url(redis_url)
        await asyncio.wait_for(r.ping(), timeout=3)
        info = await r.info("server")
        fix_count = 0
        cursor = 0
        while True:
            cursor, keys = await r.scan(cursor, match="fix:*", count=100)
            fix_count += len(keys)
            if cursor == 0: break
        await r.aclose()
        elapsed = (time.perf_counter() - start) * 1000
        return CheckResult("redis", "ok",
                           f"v{info.get('redis_version')} fix_keys={fix_count}",
                           elapsed)
    except ImportError:
        return CheckResult("redis", "skip", "redis package not installed")
    except Exception as e:
        return CheckResult("redis", "error", str(e)[:100],
                           (time.perf_counter() - start) * 1000)


async def check_llm(local_url: str) -> CheckResult:
    start = time.perf_counter()
    # Strip /v1 suffix for health endpoint
    health_url = local_url.rstrip("/v1").rstrip("/") + "/health"
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(health_url)
            elapsed = (time.perf_counter() - start) * 1000
            if resp.status_code == 200:
                return CheckResult("local_llm", "ok", "llama.cpp responding", elapsed)
            return CheckResult("local_llm", "warn",
                               f"HTTP {resp.status_code} — model may be loading", elapsed)
    except Exception as e:
        return CheckResult("local_llm", "warn",
                           f"Not running (start with: docker compose --profile llm up -d llamacpp)",
                           (time.perf_counter() - start) * 1000)


async def check_celery() -> CheckResult:
    start = time.perf_counter()
    try:
        from app.tasks.repair_tasks import celery_app
        inspect = celery_app.control.inspect(timeout=3)
        active = inspect.active()
        elapsed = (time.perf_counter() - start) * 1000
        if active is not None:
            worker_count = len(active)
            return CheckResult("celery", "ok", f"{worker_count} workers active", elapsed)
        return CheckResult("celery", "warn", "No workers responding", elapsed)
    except Exception as e:
        return CheckResult("celery", "warn",
                           f"Not running (start: docker compose up -d worker)",
                           (time.perf_counter() - start) * 1000)


async def check_embeddings() -> CheckResult:
    start = time.perf_counter()
    try:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
        embedding = model.encode(["test error traceback"], normalize_embeddings=True)
        assert len(embedding[0]) == 384
        elapsed = (time.perf_counter() - start) * 1000
        return CheckResult("embeddings", "ok",
                           f"all-MiniLM-L6-v2 loaded, dim=384", elapsed)
    except ImportError:
        return CheckResult("embeddings", "warn",
                           "sentence-transformers not installed — vector search degraded",
                           (time.perf_counter() - start) * 1000)
    except Exception as e:
        return CheckResult("embeddings", "warn", str(e)[:100],
                           (time.perf_counter() - start) * 1000)


async def check_rust_core() -> CheckResult:
    start = time.perf_counter()
    try:
        import autofix_core
        metrics = autofix_core.get_metrics()
        # Test fingerprint
        fp = autofix_core.structural_hash_blake3(
            "ModuleNotFoundError", [("app.main", "startup")],
            "No module named 'sqlalchemy'", "sqlalchemy", "sqlalchemy"
        )
        assert len(fp) == 64
        elapsed = (time.perf_counter() - start) * 1000
        return CheckResult("rust_core", "ok",
                           f"Blake3 fingerprint working, metrics={metrics}",
                           elapsed)
    except ImportError:
        return CheckResult("rust_core", "warn",
                           "autofix_core not built — run: make rust-build",
                           (time.perf_counter() - start) * 1000)
    except Exception as e:
        return CheckResult("rust_core", "error", str(e)[:100],
                           (time.perf_counter() - start) * 1000)


async def run_all_checks(
    api_url: str,
    db_url: str,
    redis_url: str,
    llm_url: str,
) -> list[CheckResult]:
    checks = await asyncio.gather(
        check_api(api_url),
        check_postgres(db_url),
        check_redis(redis_url),
        check_llm(llm_url),
        check_celery(),
        check_embeddings(),
        check_rust_core(),
        return_exceptions=True
    )
    return [c if isinstance(c, CheckResult) else CheckResult("unknown", "error", str(c))
            for c in checks]


def print_results(results: list[CheckResult]) -> bool:
    STATUS_ICON = {"ok": "✅", "warn": "⚠️ ", "error": "❌", "skip": "⏭️ "}
    all_ok = True
    print("\n" + "═" * 60)
    print("  AutoFix AI v5.0 — Infrastructure Health Check")
    print("═" * 60)
    for r in results:
        icon = STATUS_ICON.get(r.status, "?")
        print(f"  {icon} {r.name:<20} {r.message[:50]:<50} ({r.elapsed_ms:.0f}ms)")
        if r.status == "error":
            all_ok = False
    print("═" * 60)
    ok_count  = sum(1 for r in results if r.status == "ok")
    warn_count = sum(1 for r in results if r.status == "warn")
    err_count  = sum(1 for r in results if r.status == "error")
    print(f"  {ok_count} ok  {warn_count} warnings  {err_count} errors")
    if all_ok:
        print("  ✅ All systems ready for demo!")
    else:
        print("  ❌ Some checks failed — fix before demo")
    print()
    return all_ok


async def main() -> None:
    import sys
    sys.path.insert(0, ".")

    parser = argparse.ArgumentParser(description="AutoFix AI health check")
    parser.add_argument("--api-url",   default=os.environ.get("AUTOFIX_API_URL", "http://localhost:8000"))
    parser.add_argument("--db-url",    default=os.environ.get("DATABASE_URL", "postgresql+asyncpg://autofix:autofix@localhost:5432/autofix"))
    parser.add_argument("--redis-url", default=os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    parser.add_argument("--llm-url",   default=os.environ.get("LOCAL_MODEL_URL", "http://localhost:8081/v1"))
    parser.add_argument("--json",      action="store_true", help="Output JSON")
    parser.add_argument("--fail-fast", action="store_true", help="Exit 1 if any check fails")
    args = parser.parse_args()

    results = await run_all_checks(args.api_url, args.db_url, args.redis_url, args.llm_url)

    if args.json:
        print(json.dumps([
            {"name": r.name, "status": r.status, "message": r.message,
             "elapsed_ms": r.elapsed_ms, "details": r.details}
            for r in results
        ], indent=2))
    else:
        all_ok = print_results(results)
        if args.fail_fast and not all_ok:
            sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
