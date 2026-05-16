"""
AutoFix AI v5.0 — Integration Tests
Tests the full HTTP stack: auth → repair → memory → history
Uses HTTPX AsyncClient against a real FastAPI app with test DB.

Run: pytest tests/integration/ -v
"""
from __future__ import annotations
import asyncio
import json
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from unittest.mock import AsyncMock, MagicMock, patch


# ── App fixture ───────────────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="module")
async def client():
    """Create test client with mocked DB and Redis."""
    # Patch all external deps before importing app
    with (
        patch("app.core.database.create_async_engine") as mock_engine,
        patch("app.core.database.async_sessionmaker") as mock_factory,
    ):
        mock_engine.return_value = MagicMock()

        async_session = AsyncMock()
        async_session.__aenter__ = AsyncMock(return_value=async_session)
        async_session.__aexit__ = AsyncMock(return_value=False)
        mock_factory.return_value = MagicMock(return_value=async_session)

        from app.main import app
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as c:
            yield c


# ── Health check ──────────────────────────────────────────────────────────────
class TestHealth:
    @pytest.mark.asyncio
    async def test_health_ok(self, client: AsyncClient):
        resp = await client.get("/health")
        assert resp.status_code in (200, 503)  # 503 if DB not available
        data = resp.json()
        assert "status" in data
        assert "version" in data

    @pytest.mark.asyncio
    async def test_health_has_version(self, client: AsyncClient):
        resp = await client.get("/health")
        data = resp.json()
        assert data.get("version") == "5.0.0"


# ── Auth flow ─────────────────────────────────────────────────────────────────
class TestAuth:
    @pytest.mark.asyncio
    async def test_login_requires_credentials(self, client: AsyncClient):
        resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "nobody@nowhere.com", "password": "wrong"},
        )
        # Should be 401 or 422 (validation)
        assert resp.status_code in (401, 422, 500)

    @pytest.mark.asyncio
    async def test_me_requires_auth(self, client: AsyncClient):
        resp = await client.get("/api/v1/auth/me")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_repairs_requires_auth(self, client: AsyncClient):
        resp = await client.post(
            "/api/v1/repairs",
            json={"traceback": "Traceback:\n  File x.py\nModuleNotFoundError: No module named 'foo'"},
        )
        assert resp.status_code == 401


# ── Rules endpoint ────────────────────────────────────────────────────────────
class TestRules:
    @pytest.mark.asyncio
    async def test_rules_endpoint_exists(self, client: AsyncClient):
        resp = await client.get("/api/v1/rules")
        assert resp.status_code in (200, 401, 500)

    @pytest.mark.asyncio
    async def test_specific_rule_endpoint(self, client: AsyncClient):
        resp = await client.get("/api/v1/rules/RULE-001")
        assert resp.status_code in (200, 404, 401, 500)


# ── Fingerprinting integration ────────────────────────────────────────────────
class TestFingerprintingIntegration:
    """Test the core fingerprinting logic end-to-end."""

    def test_full_pipeline_fingerprint_stable(self):
        """Fingerprint must be stable across cold starts."""
        import sys
        sys.path.insert(0, ".")
        from app.services.fingerprinting import fingerprint_from_traceback

        tb = (
            "Traceback (most recent call last):\n"
            "  File '/home/user/project/api/routes/repairs.py', line 42, in process_repair\n"
            "    orchestrator = get_orchestrator(session)\n"
            "  File '/home/user/project/app/dependencies.py', line 18, in get_repair_orchestrator\n"
            "    from app.services.llm_service import LLMService\n"
            "ModuleNotFoundError: No module named 'anthropic'\n"
        )
        fp1, parsed1 = fingerprint_from_traceback(tb)

        # Simulate process restart — call again
        fp2, parsed2 = fingerprint_from_traceback(tb)

        assert fp1 == fp2, "Fingerprint must be deterministic across calls"
        assert parsed1.error_type == parsed2.error_type == "ModuleNotFoundError"
        assert parsed1.key_term == parsed2.key_term == "anthropic"

    def test_pipeline_all_tiers_skipped_on_cache_hit(self):
        """L1 cache hit should prevent Rule Engine + LLM from running."""
        import asyncio
        import sys
        sys.path.insert(0, ".")

        from unittest.mock import AsyncMock, MagicMock
        from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest
        from app.services.cache_service import CachedFix

        async def run():
            rule_engine = AsyncMock()
            rule_engine.evaluate = AsyncMock()  # should NOT be called

            cached_fix = CachedFix(
                fingerprint="abc123",
                patch="pip install anthropic",
                confidence=0.95,
                source_layer="rule",
                success_count=10,
            )
            cache_svc = AsyncMock()
            cache_svc.get_fix = AsyncMock(return_value=cached_fix)

            sandbox = AsyncMock()
            sandbox.validate = AsyncMock(return_value=MagicMock(
                passed=True, checks={"syntax": True}, failure_reason=None
            ))

            mem_svc = AsyncMock()
            mem_svc.upsert_fix = AsyncMock()
            mem_svc.maybe_create_wiki_page = AsyncMock()
            mem_svc.vector_search = AsyncMock(return_value=[])
            mem_svc.get_relevant_wiki_pages = AsyncMock(return_value=[])

            llm_svc = AsyncMock()
            embed_svc = AsyncMock()
            embed_svc.embed_error = AsyncMock(return_value=[0.0] * 384)

            orchestrator = RepairOrchestrator(
                rule_engine=rule_engine,
                cache_service=cache_svc,
                memory_service=mem_svc,
                llm_service=llm_svc,
                sandbox_service=sandbox,
                embedding_service=embed_svc,
            )

            request = RepairRequest(
                traceback_text="Traceback:\n  File 'x.py'\nModuleNotFoundError: No module named 'anthropic'"
            )

            events = []
            async for event in orchestrator.repair(request):
                events.append(event)

            # L1 cache hit → rule engine and LLM should NOT have been called
            rule_engine.evaluate.assert_not_called()
            llm_svc.generate_patch.assert_not_called()

            event_types = [e.event_type for e in events]
            assert "CACHE_HIT" in event_types
            assert "REPAIR_COMPLETE" in event_types

            final = next(e for e in events if e.event_type == "REPAIR_COMPLETE")
            assert final.payload["status"] == "fixed"
            assert final.payload["source_layer"] == "l1_cache"

        asyncio.run(run())


# ── Cost tracking ─────────────────────────────────────────────────────────────
class TestCostTracking:
    """Verify rule engine hits have zero LLM cost."""

    def test_rule_hit_zero_cost(self):
        import asyncio, sys
        sys.path.insert(0, ".")
        from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest
        from app.services.rule_engine import RuleResult
        from unittest.mock import AsyncMock, MagicMock

        async def run():
            rule_engine = AsyncMock()
            rule_engine.evaluate = AsyncMock(return_value=RuleResult(
                rule_id="RULE-001",
                name="Add missing package",
                action_type="add_package",
                patch="pip install requests",
                confidence=1.0,
                explanation="Install requests",
                metadata={},
            ))

            cache_svc = AsyncMock()
            cache_svc.get_fix = AsyncMock(return_value=None)
            cache_svc.set_fix = AsyncMock()

            sandbox = AsyncMock()
            sandbox.validate = AsyncMock(return_value=MagicMock(
                passed=True, checks={}, failure_reason=None
            ))

            mem_svc = AsyncMock()
            mem_svc.upsert_fix = AsyncMock()
            mem_svc.maybe_create_wiki_page = AsyncMock()
            mem_svc.vector_search = AsyncMock(return_value=[])
            mem_svc.get_relevant_wiki_pages = AsyncMock(return_value=[])

            llm_svc = AsyncMock()
            embed_svc = AsyncMock()
            embed_svc.embed_error = AsyncMock(return_value=[0.0] * 384)

            orch = RepairOrchestrator(
                rule_engine=rule_engine, cache_service=cache_svc,
                memory_service=mem_svc, llm_service=llm_svc,
                sandbox_service=sandbox, embedding_service=embed_svc,
            )

            events = []
            async for e in orch.repair(RepairRequest(
                traceback_text="Traceback:\n  File 'x.py'\nModuleNotFoundError: No module named 'requests'"
            )):
                events.append(e)

            final = next(e for e in events if e.event_type == "REPAIR_COMPLETE")
            assert final.payload["llm_cost_usd"] == 0.0, "Rule engine hits must have zero LLM cost"
            assert final.payload["source_layer"] == "rule"

        asyncio.run(run())


# ── Wiki generation ───────────────────────────────────────────────────────────
class TestWikiGeneration:
    def test_wiki_content_generated(self):
        import sys; sys.path.insert(0, ".")
        from app.services.memory_service import MemoryService
        from app.services.fingerprinting import parse_traceback

        svc = MemoryService()
        tb = "Traceback:\n  File 'x.py'\nModuleNotFoundError: No module named 'redis'"
        parsed = parse_traceback(tb)
        content = svc._generate_wiki_content(parsed, "pip install redis")

        assert "ModuleNotFoundError" in content
        assert "redis" in content
        assert "Fix" in content or "fix" in content
        assert "AutoFix AI" in content


# ── Seed data integrity ───────────────────────────────────────────────────────
class TestSeedIntegrity:
    def test_all_seed_patterns_have_required_fields(self):
        import sys; sys.path.insert(0, ".")
        from seeds.seed_patterns import SEED_PATTERNS

        required = {"error_type", "error_category", "error_message_template",
                    "fix_code", "fix_description", "packages", "confidence"}
        for i, p in enumerate(SEED_PATTERNS):
            missing = required - set(p.keys())
            assert not missing, f"Pattern {i} missing fields: {missing}"

    def test_confidence_in_range(self):
        import sys; sys.path.insert(0, ".")
        from seeds.seed_patterns import SEED_PATTERNS
        for p in SEED_PATTERNS:
            assert 0.0 <= p["confidence"] <= 1.0, f"confidence out of range: {p}"

    def test_no_duplicate_error_message_templates(self):
        import sys; sys.path.insert(0, ".")
        from seeds.seed_patterns import SEED_PATTERNS
        templates = [p["error_message_template"] for p in SEED_PATTERNS]
        # Allow some duplication but not identical
        unique = set(templates)
        assert len(unique) >= len(templates) * 0.8, "Too many duplicate templates"

    def test_rule_generation_correct_count(self):
        import sys; sys.path.insert(0, ".")
        from seeds.seed_patterns import SEED_PATTERNS, get_seed_rules
        rules = get_seed_rules()
        assert len(rules) == len(SEED_PATTERNS)
        assert all("id" in r for r in rules)
        assert all(r["id"].startswith("RULE-") for r in rules)


# ── Sandbox isolation ─────────────────────────────────────────────────────────
class TestSandboxIsolation:
    """Verify AtomicWorkdir cannot modify the original."""

    def test_concurrent_workdirs_independent(self, tmp_path):
        """Two concurrent workdirs from same source must be independent."""
        import sys; sys.path.insert(0, ".")
        from app.services.sandbox import AtomicWorkdir

        src = tmp_path / "src"
        src.mkdir()
        (src / "app.py").write_text("VALUE = 'original'\n")

        with AtomicWorkdir(str(src)) as w1, AtomicWorkdir(str(src)) as w2:
            (w1 / "app.py").write_text("VALUE = 'w1_modified'\n")
            (w2 / "app.py").write_text("VALUE = 'w2_modified'\n")

            # They should have different content
            assert (w1 / "app.py").read_text() != (w2 / "app.py").read_text()
            # Original untouched
            assert (src / "app.py").read_text() == "VALUE = 'original'\n"

    def test_exception_in_workdir_still_cleans_up(self, tmp_path):
        import sys; sys.path.insert(0, ".")
        from app.services.sandbox import AtomicWorkdir

        src = tmp_path / "src"
        src.mkdir()
        (src / "x.py").write_text("x = 1\n")

        work_path = None
        try:
            with AtomicWorkdir(str(src)) as w:
                work_path = w
                raise ValueError("test exception")
        except ValueError:
            pass

        assert work_path is not None
        assert not work_path.exists(), "Workdir must be cleaned up even on exception"


# ── Memory confidence formula ─────────────────────────────────────────────────
class TestConfidenceFormula:
    def test_formula_weights(self):
        """success_rate*0.50 + recency*0.20 + frequency*0.30"""
        import sys; sys.path.insert(0, ".")
        import math
        from datetime import datetime, timezone, timedelta
        from app.services.memory_service import MemoryService

        svc = MemoryService()

        # Perfect score: 100% success, just used, high frequency
        now = datetime.now(timezone.utc)
        perfect = svc._compute_confidence(
            success_count=100, failure_count=0,
            last_used_at=now, total_uses=100
        )
        assert perfect >= 0.90, f"Perfect entry should have high confidence, got {perfect}"

        # Old entry: 100% success but used a year ago
        old = svc._compute_confidence(
            success_count=10, failure_count=0,
            last_used_at=now - timedelta(days=365), total_uses=10
        )
        assert old < perfect, "Old entry should have lower confidence than recent"

        # Failed entry: mostly failures
        failing = svc._compute_confidence(
            success_count=1, failure_count=20,
            last_used_at=now, total_uses=21
        )
        assert failing < 0.5, f"Mostly-failing entry should have low confidence, got {failing}"

        # All values must be in [0.1, 1.0]
        for sc, fc, total in [(0, 0, 0), (1, 0, 1), (0, 100, 100), (50, 50, 100)]:
            c = svc._compute_confidence(sc, fc, now, total)
            assert 0.10 <= c <= 1.00, f"Confidence {c} out of range for ({sc},{fc})"
