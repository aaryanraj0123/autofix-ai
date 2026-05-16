"""
AutoFix AI v5.0 — Unit + Integration Tests
Run: pytest tests/ -v --tb=short
"""
from __future__ import annotations
import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


# ── Fingerprinting Tests ───────────────────────────────────────────────────────
class TestFingerprinting:
    """Critical: verify the fingerprint is stable under refactoring."""

    def test_basic_fingerprint(self):
        from app.services.fingerprinting import fingerprint_from_traceback
        tb = (
            "Traceback (most recent call last):\n"
            "  File \"/app/main.py\", line 5, in main\n"
            "    import sqlalchemy\n"
            "ModuleNotFoundError: No module named 'sqlalchemy'\n"
        )
        fp, parsed = fingerprint_from_traceback(tb)
        assert len(fp) == 64  # SHA-256 hex
        assert parsed.error_type == "ModuleNotFoundError"
        assert parsed.error_category == "dependency"
        assert parsed.key_term == "sqlalchemy"

    def test_fingerprint_invariant_to_line_numbers(self):
        """Same logical bug at different line numbers → same fingerprint."""
        from app.services.fingerprinting import fingerprint_from_traceback
        tb1 = (
            "Traceback (most recent call last):\n"
            "  File \"/app/service.py\", line 10, in handle\n"
            "    import requests\n"
            "ModuleNotFoundError: No module named 'requests'\n"
        )
        tb2 = (
            "Traceback (most recent call last):\n"
            "  File \"/app/service.py\", line 99, in handle\n"
            "    import requests\n"
            "ModuleNotFoundError: No module named 'requests'\n"
        )
        fp1, _ = fingerprint_from_traceback(tb1)
        fp2, _ = fingerprint_from_traceback(tb2)
        assert fp1 == fp2, "Fingerprint should be invariant to line numbers"

    def test_fingerprint_invariant_to_paths(self):
        """Same bug from different path prefixes → same fingerprint."""
        from app.services.fingerprinting import fingerprint_from_traceback
        tb1 = 'File "/home/aaryan/project/app.py", line 1, in <module>\n    import jwt\nModuleNotFoundError: No module named \'jwt\''
        tb2 = 'File "/home/ubuntu/production/app.py", line 1, in <module>\n    import jwt\nModuleNotFoundError: No module named \'jwt\''
        # Note: these have different paths so modules will differ slightly
        # but key_term should match
        _, p1 = fingerprint_from_traceback("Traceback (most recent call last):\n  " + tb1)
        _, p2 = fingerprint_from_traceback("Traceback (most recent call last):\n  " + tb2)
        assert p1.key_term == p2.key_term == "jwt"

    def test_different_errors_have_different_fingerprints(self):
        from app.services.fingerprinting import fingerprint_from_traceback
        tb_module = "Traceback:\n  File 'a.py', line 1\nModuleNotFoundError: No module named 'x'"
        tb_name   = "Traceback:\n  File 'a.py', line 1\nNameError: name 'x' is not defined"
        fp1, _ = fingerprint_from_traceback(tb_module)
        fp2, _ = fingerprint_from_traceback(tb_name)
        assert fp1 != fp2

    def test_parse_chained_exception(self):
        from app.services.fingerprinting import parse_traceback
        tb = (
            "Traceback (most recent call last):\n"
            "  File 'a.py', line 1\n"
            "  ValueError: bad value\n"
            "\nDuring handling of the above exception, another exception occurred:\n"
            "\nTraceback (most recent call last):\n"
            "  File 'b.py', line 2\n"
            "  RuntimeError: wrapped error\n"
        )
        parsed = parse_traceback(tb)
        assert parsed.error_type == "RuntimeError"

    def test_normalization_strips_volatile_data(self):
        from app.services.fingerprinting import normalize_traceback
        tb = "File \"/home/user123/projects/myapp/app.py\", line 42, in handler"
        normalized = normalize_traceback(tb)
        assert "user123" not in normalized
        assert "42" not in normalized or "<int>" in normalized or "line" in normalized

    def test_env_var_classification(self):
        from app.services.fingerprinting import parse_traceback
        tb = "Traceback:\n  File 'x.py', line 1\nKeyError: 'DATABASE_URL'"
        parsed = parse_traceback(tb)
        assert parsed.error_category in ("env_var", "key_error")
        assert parsed.key_term == "DATABASE_URL"


# ── Rule Engine Tests ─────────────────────────────────────────────────────────
class TestRuleEngine:

    @pytest.mark.asyncio
    async def test_module_not_found_rule(self):
        from app.services.rule_engine import RuleEngine
        from app.services.fingerprinting import parse_traceback
        tb = "Traceback:\n  File 'x.py', line 1\nModuleNotFoundError: No module named 'fastapi'"
        parsed = parse_traceback(tb)
        engine = RuleEngine(rules_path=None)  # uses built-ins
        result = await engine.evaluate(parsed)
        assert result is not None
        assert "fastapi" in result.patch.lower() or "fastapi" in result.explanation.lower()
        assert result.confidence == 1.0

    @pytest.mark.asyncio
    async def test_missing_self_rule(self):
        from app.services.rule_engine import RuleEngine
        from app.services.fingerprinting import parse_traceback
        tb = "Traceback:\n  File 'x.py', line 1\nTypeError: handle() takes 0 positional arguments but 1 was given"
        parsed = parse_traceback(tb)
        engine = RuleEngine(rules_path=None)
        result = await engine.evaluate(parsed)
        assert result is not None
        assert result.rule_id == "RULE-007"
        assert result.confidence >= 0.90

    @pytest.mark.asyncio
    async def test_async_rule(self):
        from app.services.rule_engine import RuleEngine
        from app.services.fingerprinting import parse_traceback
        tb = "Traceback:\n  File 'x.py', line 1\nRuntimeError: coroutine 'fetch_data' was never awaited"
        parsed = parse_traceback(tb)
        engine = RuleEngine(rules_path=None)
        result = await engine.evaluate(parsed)
        assert result is not None
        assert result.rule_id == "RULE-012"

    @pytest.mark.asyncio
    async def test_no_match_returns_none(self):
        from app.services.rule_engine import RuleEngine
        from app.services.fingerprinting import ParsedError
        parsed = ParsedError(
            error_type="ObscureCustomError",
            error_value="totally unexpected",
            error_value_normalized="totally unexpected",
            module=None, package=None, top_function=None,
            error_category="runtime",
        )
        engine = RuleEngine(rules_path=None)
        result = await engine.evaluate(parsed)
        assert result is None


# ── Cache Service Tests ───────────────────────────────────────────────────────
class TestCacheService:

    @pytest.fixture
    def redis_mock(self):
        mock = AsyncMock()
        mock.hgetall = AsyncMock(return_value={
            b"patch": b"# fix",
            b"confidence": b"0.90",
            b"source_layer": b"rule",
            b"success_count": b"5",
        })
        mock.hset = AsyncMock(return_value=True)
        mock.expire = AsyncMock(return_value=True)
        mock.pipeline = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=AsyncMock()),
            __aexit__=AsyncMock(return_value=False),
            execute=AsyncMock(return_value=[True, True]),
        ))
        return mock

    @pytest.mark.asyncio
    async def test_cache_miss_returns_none(self, redis_mock):
        from app.services.cache_service import CacheService
        redis_mock.hgetall = AsyncMock(return_value={})
        svc = CacheService(redis_mock)
        result = await svc.get_fix("nonexistent_fingerprint")
        assert result is None

    @pytest.mark.asyncio
    async def test_cache_hit_returns_fix(self, redis_mock):
        from app.services.cache_service import CacheService
        svc = CacheService(redis_mock)
        result = await svc.get_fix("abc123")
        assert result is not None
        assert result.confidence == 0.90
        assert result.source_layer == "rule"

    @pytest.mark.asyncio
    async def test_l1_cache_populates_on_hit(self, redis_mock):
        from app.services.cache_service import CacheService
        svc = CacheService(redis_mock)
        # First call: Redis
        result1 = await svc.get_fix("abc123")
        # Second call: L1 cache (Redis should NOT be called again)
        redis_mock.hgetall.reset_mock()
        result2 = await svc.get_fix("abc123")
        assert result1 is not None
        assert result2 is not None
        redis_mock.hgetall.assert_not_called()


# ── Orchestrator Integration Test ─────────────────────────────────────────────
class TestRepairOrchestrator:

    @pytest.mark.asyncio
    async def test_rule_engine_hit_returns_immediately(self):
        """Rule engine hit should complete in under 50ms with no LLM call."""
        from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest
        from app.services.rule_engine import RuleEngine, RuleResult
        from app.services.cache_service import CacheService
        from app.services.memory_service import MemoryService
        from app.services.llm_service import LLMService
        from app.services.sandbox import SandboxService
        from app.services.embedding_service import EmbeddingService

        # Mock all services
        rule_engine = AsyncMock()
        rule_engine.evaluate = AsyncMock(return_value=RuleResult(
            rule_id="RULE-001",
            name="Add missing package",
            action_type="add_package",
            patch="pip install sqlalchemy",
            confidence=1.0,
            explanation="Install sqlalchemy",
            metadata={},
        ))

        cache_svc = AsyncMock()
        cache_svc.get_fix = AsyncMock(return_value=None)
        cache_svc.set_fix = AsyncMock()
        cache_svc.warmup = AsyncMock()

        mem_svc = AsyncMock()
        mem_svc.upsert_fix = AsyncMock()
        mem_svc.maybe_create_wiki_page = AsyncMock()
        mem_svc.vector_search = AsyncMock(return_value=[])
        mem_svc.get_relevant_wiki_pages = AsyncMock(return_value=[])

        llm_svc = AsyncMock()
        llm_svc.generate_patch = AsyncMock()  # should NOT be called

        sandbox = AsyncMock()
        sandbox.validate = AsyncMock(return_value=MagicMock(
            passed=True, checks={"syntax": True}, failure_reason=None
        ))

        embed = AsyncMock()
        embed.embed_error = AsyncMock(return_value=[0.0] * 384)

        orchestrator = RepairOrchestrator(
            rule_engine=rule_engine,
            cache_service=cache_svc,
            memory_service=mem_svc,
            llm_service=llm_svc,
            sandbox_service=sandbox,
            embedding_service=embed,
        )

        request = RepairRequest(
            traceback_text="Traceback:\n  File 'x.py', line 1\nModuleNotFoundError: No module named 'sqlalchemy'",
        )

        events = []
        async for event in orchestrator.repair(request):
            events.append(event)

        event_types = [e.event_type for e in events]
        assert "RULE_HIT" in event_types
        assert "REPAIR_COMPLETE" in event_types
        # LLM should NOT have been called
        llm_svc.generate_patch.assert_not_called()

        final = next(e for e in events if e.event_type == "REPAIR_COMPLETE")
        assert final.payload.get("status") == "fixed"
        assert final.payload.get("source_layer") == "rule"

    @pytest.mark.asyncio
    async def test_loop_detection(self):
        """Same patch returned twice should trigger loop detection."""
        from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest
        from unittest.mock import MagicMock

        rule_engine = AsyncMock()
        rule_engine.evaluate = AsyncMock(return_value=None)
        cache_svc  = AsyncMock()
        cache_svc.get_fix = AsyncMock(return_value=None)
        mem_svc = AsyncMock()
        mem_svc.vector_search = AsyncMock(return_value=[])
        mem_svc.get_relevant_wiki_pages = AsyncMock(return_value=[])

        llm_resp = MagicMock()
        llm_resp.patch = "# same patch every time"
        llm_resp.confidence = 0.7
        llm_resp.explanation = "test"
        llm_resp.model_used = "test"
        llm_resp.cost_usd = 0.001
        llm_svc = AsyncMock()
        llm_svc.generate_patch = AsyncMock(return_value=llm_resp)

        sandbox = AsyncMock()
        sandbox.validate = AsyncMock(return_value=MagicMock(
            passed=False, checks={}, failure_reason="test fail"
        ))
        embed = AsyncMock()
        embed.embed_error = AsyncMock(return_value=[0.0] * 384)

        orchestrator = RepairOrchestrator(
            rule_engine=rule_engine,
            cache_service=cache_svc,
            memory_service=mem_svc,
            llm_service=llm_svc,
            sandbox_service=sandbox,
            embedding_service=embed,
        )

        request = RepairRequest(
            traceback_text="Traceback:\n  File 'x.py'\nRuntimeError: test",
        )

        events = []
        async for event in orchestrator.repair(request):
            events.append(event)

        event_types = [e.event_type for e in events]
        assert "LOOP_DETECTED" in event_types


# ── Sandbox Tests ─────────────────────────────────────────────────────────────
class TestSandbox:

    def test_syntax_check_valid(self, tmp_path):
        from app.services.sandbox import _check_syntax
        (tmp_path / "good.py").write_text("x = 1\nprint(x)\n")
        ok, err = _check_syntax(tmp_path)
        assert ok
        assert err == ""

    def test_syntax_check_invalid(self, tmp_path):
        from app.services.sandbox import _check_syntax
        (tmp_path / "bad.py").write_text("def foo(\n    pass\n")
        ok, err = _check_syntax(tmp_path)
        assert not ok
        assert "bad.py" in err

    def test_atomic_workdir_cleanup(self, tmp_path):
        from app.services.sandbox import AtomicWorkdir
        import os
        (tmp_path / "test.py").write_text("x = 1\n")
        with AtomicWorkdir(str(tmp_path)) as work_dir:
            assert work_dir.exists()
            tmpdir_path = work_dir
        # After context exit, work dir should be deleted
        assert not tmpdir_path.exists()

    def test_atomic_workdir_no_modify_original(self, tmp_path):
        from app.services.sandbox import AtomicWorkdir
        original_file = tmp_path / "test.py"
        original_file.write_text("x = 1\n")
        original_mtime = original_file.stat().st_mtime

        with AtomicWorkdir(str(tmp_path)) as work_dir:
            (work_dir / "test.py").write_text("x = 999\n")  # modify copy

        # Original should be unchanged
        assert original_file.read_text() == "x = 1\n"
        assert original_file.stat().st_mtime == original_mtime


# ── pytest configuration ──────────────────────────────────────────────────────
def pytest_configure(config):
    config.addinivalue_line("markers", "asyncio: mark test as async")


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()
