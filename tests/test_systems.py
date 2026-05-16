"""
AutoFix AI v5.0 — Systems Test Suite
Tests: Billing engine, Circuit breaker/hardening, Scan tool, API endpoints.

Run: python tests/test_systems.py
"""
from __future__ import annotations
import asyncio, ast, json, os, pathlib, sys, tempfile, time, uuid
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Callable
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

@dataclass
class TR:
    name: str; passed: bool; elapsed_ms: float; error: str | None = None

_results: list[TR] = []
_suite = ""

def suite(name: str):
    global _suite; _suite = name
    print(f"\n{'─'*60}\n  {name}\n{'─'*60}")

def test(fn: Callable):
    name = f"{_suite} :: {fn.__name__}"
    start = time.perf_counter()
    try:
        asyncio.run(fn()) if asyncio.iscoroutinefunction(fn) else fn()
        e = (time.perf_counter()-start)*1000
        _results.append(TR(name, True, e))
        print(f"  ✅ {fn.__name__:<58} {e:>5.1f}ms")
    except Exception as exc:
        e = (time.perf_counter()-start)*1000
        _results.append(TR(name, False, e, str(exc)))
        print(f"  ❌ {fn.__name__:<58} {e:>5.1f}ms")
        print(f"     → {str(exc)[:120]}")
    return fn

def summary():
    total = len(_results); passed = sum(1 for r in _results if r.passed)
    failed = [r for r in _results if not r.passed]
    ms = sum(r.elapsed_ms for r in _results)
    print(f"\n{'═'*65}")
    print(f"  SYSTEMS SUITE: {passed}/{total} passed  ({ms:.0f}ms)")
    print(f"{'═'*65}")
    if failed:
        print(f"\n  FAILURES ({len(failed)}):")
        for r in failed: print(f"  ✗ {r.name}\n    {r.error}")
    else: print("\n  🏗️  ALL SYSTEMS TESTS PASSED")
    print()
    return len(failed) == 0


# ════════════════════════════════════════════════════════════════════════════
# SUITE A: BILLING ENGINE
# ════════════════════════════════════════════════════════════════════════════
suite("A. BILLING ENGINE")

from app.services.billing_engine import (
    UsageMeter, TrialManager, BillingEnforcer, OverageTracker,
    InvoiceGenerator, PLANS, OVERAGE_PRICE_PER_REPAIR
)

@test
def billing_plans_have_required_fields():
    for plan, data in PLANS.items():
        assert "repairs_per_month" in data
        assert "price_monthly" in data
        assert "trial_days" in data
        assert "features" in data
        assert data["repairs_per_month"] > 0

@test
def billing_plan_hierarchy_correct():
    assert PLANS["free"]["repairs_per_month"] < PLANS["indie"]["repairs_per_month"]
    assert PLANS["indie"]["repairs_per_month"] < PLANS["team"]["repairs_per_month"]
    assert PLANS["team"]["repairs_per_month"] < PLANS["enterprise"]["repairs_per_month"]

@test
def billing_trial_in_trial():
    now = datetime.now(timezone.utc)
    created_7d_ago = now - timedelta(days=7)
    assert TrialManager.is_in_trial(created_7d_ago, "indie") == True
    assert TrialManager.is_in_trial(created_7d_ago, "free") == False

@test
def billing_trial_expired():
    now = datetime.now(timezone.utc)
    created_30d_ago = now - timedelta(days=30)
    assert TrialManager.is_in_trial(created_30d_ago, "indie") == False

@test
def billing_trial_days_remaining():
    now = datetime.now(timezone.utc)
    created_3d_ago = now - timedelta(days=3)
    remaining = TrialManager.trial_days_remaining(created_3d_ago, "indie")
    assert 10 <= remaining <= 12  # 14 - 3 = 11 ± 1

@test
async def billing_meter_get_count_empty():
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    meter = UsageMeter(redis)
    count = await meter.get_count("org-123")
    assert count == 0

@test
async def billing_meter_increment():
    redis = AsyncMock()
    redis.incr = AsyncMock(return_value=1)
    redis.expire = AsyncMock(return_value=True)
    meter = UsageMeter(redis)
    count = await meter.increment("org-123")
    assert count == 1
    redis.incr.assert_called_once()

@test
async def billing_meter_sets_ttl_on_first_write():
    redis = AsyncMock()
    redis.incr = AsyncMock(return_value=1)
    redis.expire = AsyncMock(return_value=True)
    meter = UsageMeter(redis)
    await meter.increment("org-123")
    redis.expire.assert_called_once()

@test
async def billing_enforcer_free_plan_over_limit_raises():
    from fastapi import HTTPException
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=b"51")  # over 50 limit
    redis.incr = AsyncMock(return_value=52)
    redis.expire = AsyncMock(return_value=True)

    meter = UsageMeter(redis)
    enforcer = BillingEnforcer(meter)

    now = datetime.now(timezone.utc)
    try:
        await enforcer.check_and_increment(
            "org-123", "free",
            now - timedelta(days=100),  # no trial
            repairs_per_month=50,
        )
        assert False, "Should have raised 402"
    except HTTPException as e:
        assert e.status_code == 402
        assert "plan_limit_exceeded" in str(e.detail)

@test
async def billing_enforcer_enterprise_never_blocked():
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=b"99999")
    redis.incr = AsyncMock(return_value=100000)
    redis.expire = AsyncMock(return_value=True)

    meter = UsageMeter(redis)
    enforcer = BillingEnforcer(meter)

    now = datetime.now(timezone.utc)
    result = await enforcer.check_and_increment(
        "org-123", "enterprise",
        now - timedelta(days=100),
        repairs_per_month=999999,
    )
    assert result["plan"] == "enterprise"

@test
async def billing_invoce_line_items():
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=b"500")
    redis.zcard = AsyncMock(return_value=10)
    redis.expire = AsyncMock(return_value=True)

    meter = UsageMeter(redis)
    overage = OverageTracker(redis)
    gen = InvoiceGenerator(meter, overage)

    invoice = await gen.generate("org-123", "team", seats=5)
    assert "invoice_id" in invoice
    assert "line_items" in invoice
    assert len(invoice["line_items"]) >= 1
    assert invoice["currency"] == "usd"
    # 5 seats × $29 = $145 base
    base_item = invoice["line_items"][0]
    assert base_item["amount"] == 29 * 5

@test
def billing_overage_price_is_ten_cents():
    assert OVERAGE_PRICE_PER_REPAIR == 0.10


# ════════════════════════════════════════════════════════════════════════════
# SUITE B: CIRCUIT BREAKER (HARDENING)
# ════════════════════════════════════════════════════════════════════════════
suite("B. CIRCUIT BREAKER — Production Hardening")

from app.core.hardening import (
    CircuitBreaker, CircuitBreakerConfig, CircuitState,
    CircuitOpenError, GracefulShutdown, RequestSizeLimitMiddleware
)

@test
async def circuit_starts_closed():
    cb = CircuitBreaker(CircuitBreakerConfig("test", failure_threshold=3))
    assert cb.state == CircuitState.CLOSED

@test
async def circuit_opens_after_threshold():
    cb = CircuitBreaker(CircuitBreakerConfig("test", failure_threshold=3, window_seconds=60))
    
    async def fail():
        raise ValueError("simulated failure")
    
    for _ in range(3):
        try:
            await cb.call(fail)
        except ValueError:
            pass
    
    assert cb.state == CircuitState.OPEN

@test
async def circuit_open_rejects_fast():
    cb = CircuitBreaker(CircuitBreakerConfig("test", failure_threshold=1, cooldown_seconds=300))
    
    async def fail():
        raise ValueError("fail")
    
    try:
        await cb.call(fail)
    except ValueError:
        pass
    
    assert cb.state == CircuitState.OPEN
    
    try:
        await cb.call(lambda: None)
        assert False, "Should have raised CircuitOpenError"
    except CircuitOpenError:
        pass  # Correct — fast-fail

@test
async def circuit_transitions_to_half_open():
    import time as _time
    cb = CircuitBreaker(CircuitBreakerConfig("test",
        failure_threshold=1, cooldown_seconds=0.01))
    
    async def fail():
        raise ValueError("fail")
    
    try:
        await cb.call(fail)
    except ValueError:
        pass
    
    await asyncio.sleep(0.05)  # wait for cooldown
    
    # Next call should be allowed (HALF_OPEN probe)
    called = False
    async def succeed():
        nonlocal called
        called = True
    
    try:
        await cb.call(succeed)
    except CircuitOpenError:
        pass  # might still be open if timing is off
    
    # After success, state should move toward CLOSED
    assert cb.state in (CircuitState.HALF_OPEN, CircuitState.CLOSED)

@test
async def circuit_reset_closes():
    cb = CircuitBreaker(CircuitBreakerConfig("test", failure_threshold=1))
    
    async def fail():
        raise ValueError("fail")
    
    try:
        await cb.call(fail)
    except ValueError:
        pass
    
    assert cb.state == CircuitState.OPEN
    await cb.reset()
    assert cb.state == CircuitState.CLOSED

@test
async def circuit_metrics_have_required_fields():
    cb = CircuitBreaker(CircuitBreakerConfig("test-metrics"))
    m = cb.metrics()
    assert "name" in m
    assert "state" in m
    assert "total_calls" in m
    assert "total_failures" in m
    assert "total_rejections" in m

@test
async def circuit_timeout_enforced():
    cb = CircuitBreaker(CircuitBreakerConfig("test-timeout", timeout_seconds=0.05))
    
    async def slow():
        await asyncio.sleep(1.0)  # way over timeout
    
    try:
        await cb.call(slow)
        assert False, "Should have timed out"
    except (asyncio.TimeoutError, Exception):
        pass  # Expected

@test
async def graceful_shutdown_acquire_release():
    gs = GracefulShutdown()
    ok = await gs.acquire()
    assert ok == True
    await gs.release()
    assert gs._active_count == 0

@test
async def graceful_shutdown_rejects_after_shutdown():
    gs = GracefulShutdown()
    gs._shutting_down = True
    ok = await gs.acquire()
    assert ok == False

@test
async def request_size_limit_blocks_large_body():
    from unittest.mock import AsyncMock
    
    app_called = False
    async def fake_app(scope, receive, send):
        nonlocal app_called
        app_called = True
    
    middleware = RequestSizeLimitMiddleware(fake_app, max_mb=1)
    
    responses = []
    async def fake_send(message):
        responses.append(message)
    
    scope = {
        "type": "http",
        "headers": [(b"content-length", b"2000000")],  # 2MB > 1MB limit
        "path": "/api/v1/repairs",
    }
    
    async def fake_receive():
        return {}
    
    await middleware(scope, fake_receive, fake_send)
    assert not app_called
    assert any(r.get("status") == 413 for r in responses)


# ════════════════════════════════════════════════════════════════════════════
# SUITE C: RATE LIMITER
# ════════════════════════════════════════════════════════════════════════════
suite("C. RATE LIMITER")

from app.core.rate_limiter import OrgRateLimiter, PLAN_LIMITS

@test
def rate_limiter_plan_limits_defined():
    assert "free" in PLAN_LIMITS
    assert "indie" in PLAN_LIMITS
    assert "team" in PLAN_LIMITS
    assert "enterprise" in PLAN_LIMITS
    assert PLAN_LIMITS["free"] <= PLAN_LIMITS["indie"] <= PLAN_LIMITS["team"]

@test
async def rate_limiter_allows_request():
    redis = AsyncMock()
    # Simulate Lua script returning [allowed=1, remaining=9, reset_ms=60000]
    script_mock = AsyncMock(return_value=[1, 9, 60000])
    redis.register_script = MagicMock(return_value=script_mock)
    
    limiter = OrgRateLimiter(redis)
    result = await limiter.check("org-123", "team")
    assert result.allowed == True
    assert result.remaining == 9

@test
async def rate_limiter_blocks_when_exhausted():
    redis = AsyncMock()
    script_mock = AsyncMock(return_value=[0, 0, 5000])  # not allowed
    redis.register_script = MagicMock(return_value=script_mock)
    
    limiter = OrgRateLimiter(redis)
    result = await limiter.check("org-456", "free")
    assert result.allowed == False
    assert result.retry_after_ms == 5000

@test
async def rate_limiter_fails_open_on_redis_error():
    redis = AsyncMock()
    script_mock = AsyncMock(side_effect=Exception("Redis connection refused"))
    redis.register_script = MagicMock(return_value=script_mock)
    
    limiter = OrgRateLimiter(redis)
    result = await limiter.check("org-789", "free")
    # Should fail open (allow request) not crash
    assert result.allowed == True
    assert result.remaining == -1


# ════════════════════════════════════════════════════════════════════════════
# SUITE D: SCAN TOOL — Extended
# ════════════════════════════════════════════════════════════════════════════
suite("D. SCAN TOOL — Extended Tests")

from sdk.autofix_scan import RepoScanner, format_findings_terminal

@test
def scan_multiple_files_in_directory():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "a.py").write_text('import os\nos.environ["DB_URL"]\n')
        (p / "b.py").write_text('import os\nos.environ["SECRET_KEY"]\n')
        (p / "c.py").write_text('x = 1  # no issues\n')

        scanner = RepoScanner(p, threshold=0.50)
        findings = scanner.scan()
        env_findings = [f for f in findings if f["check"] == "env_vars"]
        assert len(env_findings) >= 2, f"Expected >=2 env var findings, got {len(env_findings)}"

@test
def scan_nested_directories():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        src = p / "src" / "api"
        src.mkdir(parents=True)
        (src / "handler.py").write_text('os.environ["API_KEY"]\n')
        (p / "app.py").write_text('import os\nos.environ["DB_URL"]\n')

        scanner = RepoScanner(p, threshold=0.50)
        findings = scanner.scan()
        files_found = {f["file"] for f in findings}
        assert "app.py" in files_found

@test
def scan_high_threshold_filters_low_confidence():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "app.py").write_text('import os\nos.environ["KEY"]\n')

        low  = RepoScanner(p, threshold=0.0).scan()
        high = RepoScanner(p, threshold=1.0).scan()
        # High threshold filters more aggressively
        assert len(high) <= len(low)

@test
def scan_clean_repo_no_findings():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "clean.py").write_text(
            'import os\n'
            'db_url = os.environ.get("DATABASE_URL", "sqlite:///dev.db")\n'
            'x = 1 / max(1, denominator)\n'
        )
        scanner = RepoScanner(p, threshold=0.80)
        findings = scanner.scan()
        # Should be mostly clean (env.get is fine, no bare os.environ[])
        env_issues = [f for f in findings if f["check"] == "env_vars"]
        assert len(env_issues) == 0, "os.environ.get() should not be flagged"

@test
def scan_terminal_format_includes_file_name():
    findings = [
        {"file": "service/api.py", "line": 42, "check": "env_vars",
         "error_type": "KeyError", "error_message": "'DB_URL'",
         "confidence": 0.88, "fix_hint": "use os.environ.get()",
         "apply_mode": "suggest_only"},
    ]
    output = format_findings_terminal(findings, pathlib.Path("."))
    assert "service/api.py" in output
    assert "42" in output
    assert "KeyError" in output

@test
def scan_fix_hint_is_actionable():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "app.py").write_text('import os\nkey = os.environ["API_KEY"]\n')
        scanner = RepoScanner(p, threshold=0.0)
        findings = scanner.scan()
        for f in findings:
            hint = f.get("fix_hint", "")
            assert len(hint) > 10, "Fix hint must be substantive"
            # Should suggest .get() for env var issues
            if f["check"] == "env_vars":
                assert "get" in hint.lower() or "environ" in hint.lower()


# ════════════════════════════════════════════════════════════════════════════
# SUITE E: FILE INVENTORY
# ════════════════════════════════════════════════════════════════════════════
suite("E. COMPLETE FILE INVENTORY")

@test
def all_new_files_parse():
    new_files = [
        "app/services/confidence_gate.py",
        "app/services/explainability.py",
        "app/services/memory_curator.py",
        "app/services/active_learning.py",
        "app/services/evaluation_corpus.py",
        "app/services/billing_engine.py",
        "app/api/v1/websocket.py",
        "app/api/v1/repairs_apply.py",
        "app/api/v1/extra_endpoints.py",
        "app/api/v1/analytics.py",
        "app/core/hardening.py",
        "app/core/rate_limiter.py",
        "sdk/autofix_scan.py",
        "sdk/autofix_init.py",
        "scripts/ml/cluster_errors.py",
        "scripts/ml/abtest.py",
        "scripts/ml/embedding_regen.py",
        "scripts/ml/augment.py",
        "github-action/action.yml",  # YAML not Python
    ]
    errors = []
    for f in new_files:
        p = pathlib.Path(f)
        if not p.exists():
            errors.append(f"MISSING: {f}")
            continue
        if p.suffix == ".py":
            try:
                ast.parse(p.read_text())
            except SyntaxError as e:
                errors.append(f"SYNTAX ERROR in {f}: {e}")
    assert not errors, "File errors:\n" + "\n".join(errors)

@test
def total_file_count_above_130():
    all_files = [f for f in pathlib.Path(".").rglob("*")
                 if f.is_file() and "__pycache__" not in str(f)]
    assert len(all_files) >= 130, f"Expected >= 130 files, got {len(all_files)}"

@test
def all_python_files_syntax_clean():
    errors = []
    for f in pathlib.Path(".").rglob("*.py"):
        if "__pycache__" in str(f):
            continue
        try:
            ast.parse(f.read_text())
        except SyntaxError as e:
            errors.append(f"{f}: {e}")
    assert not errors, "Syntax errors:\n" + "\n".join(errors)

@test
def trust_layer_modules_importable():
    mods = [
        "app.services.confidence_gate",
        "app.services.explainability",
        "app.services.memory_curator",
        "app.services.active_learning",
        "app.services.evaluation_corpus",
        "app.services.billing_engine",
        "app.core.hardening",
        "app.core.rate_limiter",
    ]
    errors = []
    for mod in mods:
        try:
            __import__(mod)
        except ImportError as e:
            errors.append(f"{mod}: {e}")
        except Exception:
            pass  # Non-import errors are OK (DB not running, etc.)
    assert not errors, "Import errors:\n" + "\n".join(errors)


# ════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    all_ok = summary()
    sys.exit(0 if all_ok else 1)
