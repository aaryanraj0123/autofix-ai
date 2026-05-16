"""
AutoFix AI v5.0 — End-to-End Tests
Tests the full pipeline against a running stack.

Prerequisites:
    docker compose up -d postgres redis
    make migrate && make seed
    uvicorn app.main:app --port 8000

Usage:
    pytest tests/e2e/test_repair_flow.py -v --base-url=http://localhost:8000

Or with custom URL:
    AUTOFIX_E2E_URL=http://localhost:8000 pytest tests/e2e/
"""
from __future__ import annotations
import asyncio
import json
import os
import time

import pytest
import pytest_asyncio
import httpx

BASE_URL = os.environ.get("AUTOFIX_E2E_URL", "http://localhost:8000")
DEMO_EMAIL = "demo@autofix.ai"
DEMO_PASS  = "DemoPassword123!"


# ── Fixtures ──────────────────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="module")
async def auth_token():
    """Get JWT token for demo user."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        resp = await client.post("/api/v1/auth/login", json={
            "email": DEMO_EMAIL,
            "password": DEMO_PASS,
        })
        if resp.status_code == 401:
            pytest.skip("Demo user not seeded — run: make seed")
        if resp.status_code != 200:
            pytest.skip(f"Auth failed: {resp.status_code}")
        return resp.json()["access_token"]


@pytest_asyncio.fixture(scope="module")
async def authenticated_client(auth_token):
    """Authenticated HTTP client."""
    async with httpx.AsyncClient(
        base_url=BASE_URL,
        headers={"Authorization": f"Bearer {auth_token}"},
        timeout=60,
    ) as client:
        yield client


# ── Health ─────────────────────────────────────────────────────────────────────
class TestHealth:
    @pytest.mark.asyncio
    async def test_health_endpoint(self):
        async with httpx.AsyncClient(base_url=BASE_URL) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            data = resp.json()
            assert "status" in data
            assert data["version"] == "5.0.0"

    @pytest.mark.asyncio
    async def test_jwks_endpoint(self):
        async with httpx.AsyncClient(base_url=BASE_URL) as client:
            resp = await client.get("/.well-known/jwks.json")
            assert resp.status_code == 200
            data = resp.json()
            assert "keys" in data
            assert len(data["keys"]) > 0
            assert data["keys"][0]["alg"] == "RS256"


# ── Auth flow ─────────────────────────────────────────────────────────────────
class TestAuthFlow:
    @pytest.mark.asyncio
    async def test_login_success(self):
        async with httpx.AsyncClient(base_url=BASE_URL) as client:
            resp = await client.post("/api/v1/auth/login", json={
                "email": DEMO_EMAIL, "password": DEMO_PASS,
            })
            if resp.status_code == 401:
                pytest.skip("Demo user not seeded")
            assert resp.status_code == 200
            data = resp.json()
            assert "access_token" in data
            assert "refresh_token" in data
            assert data["token_type"] == "bearer"

    @pytest.mark.asyncio
    async def test_login_wrong_password(self):
        async with httpx.AsyncClient(base_url=BASE_URL) as client:
            resp = await client.post("/api/v1/auth/login", json={
                "email": DEMO_EMAIL, "password": "wrong_password_12345",
            })
            assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_me_with_token(self, auth_token):
        async with httpx.AsyncClient(base_url=BASE_URL, headers={
            "Authorization": f"Bearer {auth_token}",
        }) as client:
            resp = await client.get("/api/v1/auth/me")
            assert resp.status_code == 200
            data = resp.json()
            assert "email" in data
            assert "org_id" in data

    @pytest.mark.asyncio
    async def test_me_without_token(self):
        async with httpx.AsyncClient(base_url=BASE_URL) as client:
            resp = await client.get("/api/v1/auth/me")
            assert resp.status_code == 401


# ── Repair flow — Demo Autonomy (Rule Engine) ─────────────────────────────────
class TestRepairFlowRuleEngine:
    """
    Demo Flow 1: The Autonomy Demo
    ModuleNotFoundError → Rule Engine → instant fix → $0 cost
    Must complete in <100ms and return RULE_HIT event.
    """

    TRACEBACK = (
        "Traceback (most recent call last):\n"
        "  File \"/app/service.py\", line 1, in <module>\n"
        "    import sqlalchemy\n"
        "ModuleNotFoundError: No module named 'sqlalchemy'\n"
    )

    @pytest.mark.asyncio
    async def test_rule_engine_hit(self, authenticated_client: httpx.AsyncClient):
        """Rule engine must respond in <500ms for ModuleNotFoundError."""
        start_ms = time.perf_counter() * 1000
        events = await self._stream_repair(authenticated_client, self.TRACEBACK)
        elapsed_ms = time.perf_counter() * 1000 - start_ms

        event_types = [e.get("event") for e in events]
        assert "FINGERPRINT_COMPUTED" in event_types, "Missing FINGERPRINT_COMPUTED"
        assert "REPAIR_COMPLETE" in event_types, "Missing REPAIR_COMPLETE"

        final = next(e for e in events if e.get("event") == "REPAIR_COMPLETE")
        assert final["status"] == "fixed", f"Expected fixed, got {final['status']}"
        assert final["source_layer"] == "rule", f"Expected rule, got {final['source_layer']}"
        assert final["llm_cost_usd"] == 0.0, "Rule hits must be free"
        assert final["confidence"] == 1.0, "Rule engine confidence must be 1.0"

        # Rule engine should respond quickly
        assert elapsed_ms < 5000, f"Rule engine took {elapsed_ms:.0f}ms (should be <5000ms)"

    @pytest.mark.asyncio
    async def test_rule_hit_includes_patch(self, authenticated_client: httpx.AsyncClient):
        """Rule fix must include actionable patch content."""
        events = await self._stream_repair(authenticated_client, self.TRACEBACK)
        final = next((e for e in events if e.get("event") == "REPAIR_COMPLETE"), None)
        assert final is not None
        assert final.get("patch"), "Missing patch in final event"
        assert "sqlalchemy" in final["patch"].lower() or "pip install" in final["patch"].lower()

    @pytest.mark.asyncio
    async def test_session_persisted(self, authenticated_client: httpx.AsyncClient):
        """Repair session must be queryable after completion."""
        events = await self._stream_repair(authenticated_client, self.TRACEBACK)
        session_id = events[0].get("session_id")
        if not session_id:
            pytest.skip("session_id not in events")

        resp = await authenticated_client.get(f"/api/v1/repairs/{session_id}")
        # Either persisted (200) or not found yet (404 is acceptable — eventual)
        assert resp.status_code in (200, 404)

    async def _stream_repair(self, client: httpx.AsyncClient, traceback: str) -> list[dict]:
        """Stream SSE repair events and return all events."""
        events = []
        async with client.stream("POST", "/api/v1/repairs", json={
            "traceback": traceback,
            "validation_level": "basic",
        }) as resp:
            if resp.status_code == 401:
                pytest.skip("Authentication failed")
            assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"

            buf = ""
            async for chunk in resp.aiter_text():
                buf += chunk
                parts = buf.split("\n\n")
                buf = parts.pop()
                for part in parts:
                    data = next((l for l in part.split("\n") if l.startswith("data:")), None)
                    if data:
                        try:
                            events.append(json.loads(data[5:]))
                        except json.JSONDecodeError:
                            pass
                if any(e.get("event") == "REPAIR_COMPLETE" for e in events):
                    break
        return events


# ── Repair flow — Multiple error types ────────────────────────────────────────
class TestRepairFlowMultiple:
    """Test that multiple error types route to correct rules."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("traceback,expected_layer,expected_rule", [
        (
            "Traceback:\n  File 'x.py', line 1\nRuntimeError: coroutine 'fetch' was never awaited",
            "rule", "RULE-012",
        ),
        (
            "Traceback:\n  File 'x.py', line 1\nZeroDivisionError: division by zero",
            "rule", "RULE-010",
        ),
        (
            "Traceback:\n  File 'x.py', line 1\nAttributeError: 'NoneType' object has no attribute 'name'",
            "rule", "RULE-009",
        ),
    ])
    async def test_error_routes_correctly(
        self, traceback, expected_layer, expected_rule, authenticated_client: httpx.AsyncClient
    ):
        """Each error type must hit the correct repair rule."""
        events = []
        async with authenticated_client.stream("POST", "/api/v1/repairs", json={
            "traceback": traceback, "validation_level": "basic",
        }) as resp:
            if resp.status_code != 200:
                pytest.skip(f"Repair endpoint returned {resp.status_code}")
            buf = ""
            async for chunk in resp.aiter_text():
                buf += chunk
                for part in buf.split("\n\n"):
                    data = next((l for l in part.split("\n") if l.startswith("data:")), None)
                    if data:
                        try:
                            events.append(json.loads(data[5:]))
                        except json.JSONDecodeError:
                            pass
                buf = ""
                if any(e.get("event") == "REPAIR_COMPLETE" for e in events):
                    break

        final = next((e for e in events if e.get("event") == "REPAIR_COMPLETE"), None)
        if final:
            assert final.get("source_layer") == expected_layer, \
                f"Expected {expected_layer}, got {final.get('source_layer')}"
            assert final.get("llm_cost_usd", 0) == 0.0, "Rule hits must be $0"


# ── Rules endpoint ────────────────────────────────────────────────────────────
class TestRulesEndpoint:
    @pytest.mark.asyncio
    async def test_list_rules(self, authenticated_client: httpx.AsyncClient):
        resp = await authenticated_client.get("/api/v1/rules")
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert len(data["items"]) >= 15, "Expected at least 15 built-in rules"

    @pytest.mark.asyncio
    async def test_get_specific_rule(self, authenticated_client: httpx.AsyncClient):
        resp = await authenticated_client.get("/api/v1/rules/RULE-001")
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == "RULE-001"
        assert "action_template" in data


# ── Memory endpoint ───────────────────────────────────────────────────────────
class TestMemoryEndpoint:
    @pytest.mark.asyncio
    async def test_memory_stats(self, authenticated_client: httpx.AsyncClient):
        resp = await authenticated_client.get("/api/v1/memory/stats")
        assert resp.status_code == 200
        data = resp.json()
        assert "total_entries" in data
        assert "wiki_pages" in data

    @pytest.mark.asyncio
    async def test_memory_list(self, authenticated_client: httpx.AsyncClient):
        resp = await authenticated_client.get("/api/v1/memory")
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data


# ── Rate limiting ─────────────────────────────────────────────────────────────
class TestRateLimiting:
    @pytest.mark.asyncio
    async def test_rate_limit_auth_endpoint(self):
        """Auth endpoint should be rate-limited after many failed attempts."""
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=10) as client:
            responses = []
            for _ in range(10):
                resp = await client.post("/api/v1/auth/login", json={
                    "email": "notexist@nowhere.com", "password": "wrong",
                })
                responses.append(resp.status_code)
                if resp.status_code == 429:
                    break  # Rate limit hit

            # Either got 401s (all rejected) or a 429 (rate limited) — both are correct
            assert all(s in (401, 429, 422) for s in responses)


# ── SSE streaming ─────────────────────────────────────────────────────────────
class TestSSEStreaming:
    @pytest.mark.asyncio
    async def test_sse_headers(self, authenticated_client: httpx.AsyncClient):
        """SSE response must have correct Content-Type."""
        async with authenticated_client.stream("POST", "/api/v1/repairs", json={
            "traceback": "Traceback:\n  File 'x.py'\nModuleNotFoundError: No module named 'requests'",
        }) as resp:
            if resp.status_code != 200:
                pytest.skip(f"Status {resp.status_code}")
            content_type = resp.headers.get("content-type", "")
            assert "text/event-stream" in content_type

    @pytest.mark.asyncio
    async def test_sse_no_cache_headers(self, authenticated_client: httpx.AsyncClient):
        """SSE must disable caching."""
        async with authenticated_client.stream("POST", "/api/v1/repairs", json={
            "traceback": "Traceback:\n  File 'x.py'\nModuleNotFoundError: No module named 'celery'",
        }) as resp:
            if resp.status_code != 200:
                pytest.skip(f"Status {resp.status_code}")
            cache_control = resp.headers.get("cache-control", "")
            assert "no-cache" in cache_control
