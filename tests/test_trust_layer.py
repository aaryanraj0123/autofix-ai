"""
AutoFix AI v5.0 — Trust-First Test Suite
Tests for the new trust/safety/explainability layer.

These tests validate the core promise: the system is conservative,
explainable, and does not learn from bad fixes.

Run: python tests/test_trust_layer.py
"""
from __future__ import annotations
import asyncio
import json
import sys
import time
import pathlib
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Callable
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

# ── Test framework ────────────────────────────────────────────────────────────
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
    print(f"  TRUST SUITE: {passed}/{total} passed  ({ms:.0f}ms)")
    print(f"{'═'*65}")
    if failed:
        print(f"\n  FAILURES ({len(failed)}):")
        for r in failed: print(f"  ✗ {r.name}\n    {r.error}")
    else: print("\n  🛡️  ALL TRUST TESTS PASSED")
    print()
    return len(failed) == 0


# ════════════════════════════════════════════════════════════════════════════
# SUITE A: CONFIDENCE GATE
# ════════════════════════════════════════════════════════════════════════════
suite("A. CONFIDENCE GATE — Core Safety Logic")

from app.services.confidence_gate import (
    ConfidenceGate, ApplyMode, SAFE_AUTO_APPLY_CATEGORIES,
    NEVER_AUTO_APPLY_CATEGORIES, TRUSTED_LAYERS_FOR_AUTO_APPLY,
    LLM_LAYERS, analyse_patch
)

gate = ConfidenceGate()

@test
def gate_llm_always_requires_review():
    """LLM output MUST NEVER be auto-applied regardless of confidence."""
    for layer in ("local_llm", "anthropic_llm"):
        d = gate.evaluate("pip install x", 1.0, layer, "dependency", "ModuleNotFoundError",
                          validation_passed=True, org_auto_apply_enabled=True)
        assert d.mode != ApplyMode.SAFE_AUTO_APPLY, \
            f"{layer} with confidence=1.0 must not auto-apply"
        assert d.mode in (ApplyMode.LLM_REVIEW, ApplyMode.SUGGEST_ONLY)

@test
def gate_low_confidence_always_suggest_only():
    """Below 0.80 confidence: ALWAYS suggest only, no exceptions."""
    for conf in (0.0, 0.3, 0.5, 0.79):
        d = gate.evaluate("pip install x", conf, "rule", "dependency",
                          "ModuleNotFoundError", validation_passed=True,
                          org_auto_apply_enabled=True)
        assert d.mode == ApplyMode.SUGGEST_ONLY, \
            f"confidence={conf} must be SUGGEST_ONLY"

@test
def gate_auth_code_always_blocked():
    """Patches touching auth logic must NEVER auto-apply."""
    auth_patch = "token = jwt.decode(secret_key='new_secret')"
    d = gate.evaluate(auth_patch, 1.0, "rule", "dependency", "Error",
                      validation_passed=True, org_auto_apply_enabled=True)
    assert d.mode == ApplyMode.SUGGEST_ONLY
    assert "touches_auth" in d.reasons

@test
def gate_db_schema_always_blocked():
    """Database schema changes must never auto-apply."""
    db_patch = "alembic upgrade head  # ALTER TABLE users ADD COLUMN secret_token"
    d = gate.evaluate(db_patch, 1.0, "rule", "dependency", "Error",
                      validation_passed=True, org_auto_apply_enabled=True)
    assert d.mode == ApplyMode.SUGGEST_ONLY
    assert any(r in ("touches_db", "touches_auth") for r in d.reasons)

@test
def gate_failed_validation_always_blocked():
    """Failed sandbox validation must block everything."""
    d = gate.evaluate("pip install x", 1.0, "rule", "dependency",
                      "ModuleNotFoundError", validation_passed=False,
                      org_auto_apply_enabled=True)
    assert d.mode == ApplyMode.SUGGEST_ONLY
    assert "sandbox_validation_failed" in d.reasons

@test
def gate_never_auto_apply_categories_blocked():
    """Specific categories are on permanent blocklist."""
    for cat in ("semantic", "architecture", "database", "security", "concurrency"):
        d = gate.evaluate("some patch", 1.0, "rule", cat, "Error",
                          validation_passed=True, org_auto_apply_enabled=True)
        assert d.mode == ApplyMode.SUGGEST_ONLY, f"{cat} must always be SUGGEST_ONLY"

@test
def gate_medium_confidence_never_auto_applies():
    """0.80-0.97 confidence: LLM review or suggest only."""
    for conf in (0.80, 0.85, 0.90, 0.96):
        d = gate.evaluate("pip install x", conf, "rule", "dependency",
                          "ModuleNotFoundError", validation_passed=True,
                          org_auto_apply_enabled=True)
        assert d.mode != ApplyMode.SAFE_AUTO_APPLY, \
            f"confidence={conf} (below 0.97) must NOT auto-apply"

@test
def gate_perfect_rule_hit_can_auto_apply():
    """Rule engine at 1.0 confidence, trivial patch, org enabled → SAFE_AUTO_APPLY."""
    d = gate.evaluate(
        "pip install sqlalchemy",   # trivial pip install
        1.0, "rule", "dependency", "ModuleNotFoundError",
        key_term="sqlalchemy",
        validation_passed=True,
        org_auto_apply_enabled=True,
    )
    assert d.mode == ApplyMode.SAFE_AUTO_APPLY, \
        f"Expected SAFE_AUTO_APPLY, got {d.mode}: {d.reasons}"

@test
def gate_auto_apply_disabled_blocks_even_perfect_fix():
    """Even a perfect rule hit won't auto-apply if org hasn't opted in."""
    d = gate.evaluate(
        "pip install requests", 1.0, "rule", "dependency", "ModuleNotFoundError",
        validation_passed=True,
        org_auto_apply_enabled=False,  # NOT enabled
    )
    assert d.mode != ApplyMode.SAFE_AUTO_APPLY

@test
def gate_multi_file_change_blocked():
    """Multi-file changes must be SUGGEST_ONLY (too risky to auto-apply)."""
    multi_file_patch = "--- a/app.py\n+++ b/app.py\n...\n--- a/models.py\n+++ b/models.py\n..."
    d = gate.evaluate(multi_file_patch, 1.0, "rule", "dependency", "Error",
                      validation_passed=True, org_auto_apply_enabled=True)
    # Should be blocked (multi-file)
    assert d.mode in (ApplyMode.SUGGEST_ONLY, ApplyMode.LLM_REVIEW)

@test
def gate_decision_has_developer_explanation():
    """Every gate decision must have a human-readable explanation."""
    d = gate.evaluate("pip install x", 0.5, "rule", "dependency", "ModuleNotFoundError",
                      validation_passed=True, org_auto_apply_enabled=False)
    assert d.explain_to_dev
    assert len(d.explain_to_dev) > 20, "Explanation must be substantive"

@test
def gate_decision_has_evidence():
    """Every gate decision must list evidence."""
    d = gate.evaluate("pip install x", 1.0, "rule", "dependency", "ModuleNotFoundError",
                      validation_passed=True, org_auto_apply_enabled=True)
    assert d.evidence, "Decision must include evidence list"
    assert len(d.evidence) >= 1

@test
def gate_decision_tracks_refused_changes():
    """Every blocked decision must state what was refused."""
    d = gate.evaluate(
        "ALTER TABLE users ADD COLUMN token TEXT",
        1.0, "rule", "database", "OperationalError",
        validation_passed=True, org_auto_apply_enabled=True,
    )
    assert d.refused_changes, "Decision must list refused changes"

@test
def gate_no_safe_apply_below_97_pct():
    """Critical: 0.97 is the exact threshold for safe auto-apply."""
    below = gate.evaluate("pip install x", 0.969, "rule", "dependency",
                           "ModuleNotFoundError", validation_passed=True,
                           org_auto_apply_enabled=True)
    assert below.mode != ApplyMode.SAFE_AUTO_APPLY

    at_threshold = gate.evaluate("pip install x", 0.970, "rule", "dependency",
                                  "ModuleNotFoundError", validation_passed=True,
                                  org_auto_apply_enabled=True)
    assert at_threshold.mode == ApplyMode.SAFE_AUTO_APPLY, \
        f"Exactly 0.97 should auto-apply for trusted layer+trivial patch"


# ════════════════════════════════════════════════════════════════════════════
# SUITE B: PATCH ANALYSER
# ════════════════════════════════════════════════════════════════════════════
suite("B. PATCH ANALYSER — Risk Classification")

@test
def analyser_detects_pip_install_trivial():
    m = analyse_patch("pip install sqlalchemy\n# or: pip install sqlalchemy==2.0")
    assert m.change_type == "dependency"
    assert m.is_trivial

@test
def analyser_detects_env_var_guard():
    m = analyse_patch('db_url = os.environ.get("DATABASE_URL", "sqlite://")')
    assert m.change_type == "env_guard"
    assert m.is_trivial

@test
def analyser_detects_auth_code():
    m = analyse_patch("jwt_secret = os.environ['JWT_SECRET_KEY']\ntoken = jwt.encode(payload, jwt_secret)")
    assert m.touches_auth or m.touches_secrets

@test
def analyser_detects_database_migration():
    m = analyse_patch("alembic.op.add_column('users', sa.Column('secret', sa.String))")
    assert m.touches_db

@test
def analyser_detects_multi_file_change():
    multi = "+++ b/app.py\n...\n+++ b/models.py\n..."
    m = analyse_patch(multi)
    assert not m.is_single_file

@test
def analyser_empty_patch_not_trivial():
    m = analyse_patch("")
    assert not m.is_trivial
    assert m.line_count == 0

@test
def analyser_semantic_change_not_trivial():
    semantic = (
        "--- a/service.py\n+++ b/service.py\n"
        "-    def compute_result(self, x, y):\n"
        "-        return x + y\n"
        "+    def compute_result(self, x, y):\n"
        "+        return x * y  # changed logic\n"
    )
    m = analyse_patch(semantic)
    assert m.change_type == "semantic"
    assert not m.is_trivial


# ════════════════════════════════════════════════════════════════════════════
# SUITE C: EXPLAINABILITY ENGINE
# ════════════════════════════════════════════════════════════════════════════
suite("C. EXPLAINABILITY ENGINE — Developer-Facing Output")

from app.services.explainability import ExplainabilityEngine

explainer = ExplainabilityEngine()

@test
def explain_always_produces_root_cause():
    exp = explainer.explain(
        "ModuleNotFoundError", "dependency", "No module named 'sqlalchemy'",
        "sqlalchemy", "pip install sqlalchemy", 1.0, "rule",
        rule_id="RULE-001", rule_name="Add missing package",
    )
    assert exp.root_cause
    assert "sqlalchemy" in exp.root_cause.lower() or "install" in exp.root_cause.lower()

@test
def explain_ci_headline_is_one_line():
    exp = explainer.explain(
        "ModuleNotFoundError", "dependency", "No module named 'requests'",
        "requests", "pip install requests", 1.0, "rule",
    )
    assert "\n" not in exp.ci_headline, "CI headline must be a single line"
    assert len(exp.ci_headline) < 200, "CI headline must be concise"

@test
def explain_pr_markdown_has_all_sections():
    exp = explainer.explain(
        "KeyError", "env_var", "'DATABASE_URL'",
        "DATABASE_URL", "os.environ.get('DATABASE_URL', 'sqlite://')",
        0.90, "rule", rule_id="RULE-003",
    )
    md = exp.pr_markdown
    assert "What broke" in md
    assert "Why this patch is safe" in md
    assert "AutoFix AI" in md

@test
def explain_includes_cost_for_llm():
    exp = explainer.explain(
        "RuntimeError", "runtime", "coroutine not awaited",
        None, "await fetch_data()", 0.85, "anthropic_llm",
        cost_usd=0.0063,
    )
    assert "0.0063" in exp.pr_markdown or "0.006" in exp.pr_markdown

@test
def explain_shows_refused_changes():
    exp = explainer.explain(
        "AttributeError", "attribute_error", "'NoneType' has no attribute 'name'",
        None, "if obj is not None: obj.name", 0.90, "rule",
        refused_changes=["Modifying the function signature", "Adding type annotations"],
    )
    assert "refused" in exp.pr_markdown.lower() or "Refused" in exp.pr_markdown

@test
def explain_shows_validation_checks():
    exp = explainer.explain(
        "ModuleNotFoundError", "dependency", "No module named 'redis'",
        "redis", "pip install redis", 1.0, "rule",
        validation_checks={"syntax": True, "imports": True},
    )
    assert "syntax" in exp.pr_markdown.lower() or "Validation" in exp.pr_markdown

@test
def explain_structured_is_valid_json():
    exp = explainer.explain(
        "ZeroDivisionError", "zero_division", "division by zero",
        None, "if divisor != 0: result = numerator / divisor", 0.88, "rule",
        rule_id="RULE-010",
    )
    # structured must be JSON-serializable
    json_str = json.dumps(exp.structured)
    assert json_str
    parsed = json.loads(json_str)
    assert "root_cause" in parsed

@test
def explain_env_var_uses_correct_template():
    exp = explainer.explain(
        "KeyError", "env_var", "'API_KEY'", "API_KEY",
        "os.environ.get('API_KEY', '')", 0.90, "rule",
    )
    assert "API_KEY" in exp.root_cause
    assert "os.environ" in exp.root_cause.lower() or "env" in exp.root_cause.lower()

@test
def explain_ci_output_includes_status():
    exp = explainer.explain(
        "ModuleNotFoundError", "dependency", "No module named 'pandas'",
        "pandas", "pip install pandas", 1.0, "rule",
        apply_mode="safe_auto_apply",
    )
    ci_out = explainer.format_ci_output(exp)
    assert "AutoFix" in ci_out
    assert len(ci_out) < 500


# ════════════════════════════════════════════════════════════════════════════
# SUITE D: MEMORY CURATOR
# ════════════════════════════════════════════════════════════════════════════
suite("D. MEMORY CURATOR — What Gets Stored")

from app.services.memory_curator import (
    MemoryCurator, CurationDecision,
    MIN_CONFIDENCE_FOR_STORAGE, TRUSTED_LAYERS, NEVER_STORE_LAYERS
)

curator = MemoryCurator()

@test
def curator_llm_without_approval_gets_review():
    """LLM output without human approval → REVIEW (not ACCEPT)."""
    for layer in ("local_llm", "anthropic_llm"):
        r = curator.evaluate(source_layer=layer, confidence=1.0,
                              validation_passed=True, was_reverted=False,
                              was_human_approved=False, success_count=10)
        assert r.decision == CurationDecision.REVIEW, \
            f"{layer} without approval must be REVIEW, not {r.decision}"

@test
def curator_llm_with_approval_gets_accepted():
    """LLM output WITH explicit human approval → ACCEPT."""
    r = curator.evaluate("anthropic_llm", 0.90, True, False, True, 5)
    assert r.decision == CurationDecision.ACCEPT

@test
def curator_reverted_fix_always_rejected():
    """Reverted fix MUST NEVER enter memory."""
    for layer in ("rule", "l1_cache", "vector_cache", "anthropic_llm"):
        r = curator.evaluate(layer, 1.0, True, was_reverted=True, was_human_approved=True)
        assert r.decision == CurationDecision.REJECT, \
            f"Reverted fix from {layer} must be REJECT"

@test
def curator_failed_validation_always_rejected():
    """Unvalidated patch must never be stored."""
    r = curator.evaluate("rule", 1.0, validation_passed=False)
    assert r.decision == CurationDecision.REJECT

@test
def curator_low_confidence_rejected():
    """Below minimum confidence threshold → REJECT."""
    for conf in (0.0, 0.50, 0.89):
        r = curator.evaluate("rule", conf, True, False, False, 0)
        assert r.decision == CurationDecision.REJECT, \
            f"confidence={conf} below {MIN_CONFIDENCE_FOR_STORAGE} must be REJECT"

@test
def curator_trusted_layer_high_confidence_accepted():
    """Rule engine at high confidence → immediate ACCEPT."""
    for layer in ("rule", "l1_cache"):
        r = curator.evaluate(layer, 0.97, True, False, False, 0)
        assert r.decision == CurationDecision.ACCEPT, \
            f"{layer} at 0.97 confidence must be ACCEPT"

@test
def curator_sensitive_code_always_rejected():
    """Auth/secrets-touching patches must never be stored."""
    r = curator.evaluate("rule", 1.0, True, False, False, 100,
                          touches_sensitive=True)
    assert r.decision == CurationDecision.REJECT

@test
def curator_multi_file_rejected():
    """Multi-file patches are too specific — don't store."""
    r = curator.evaluate("rule", 1.0, True, False, False, 5,
                          is_multi_file=True)
    assert r.decision == CurationDecision.REJECT

@test
def curator_vector_cache_needs_success_count():
    """Vector cache results need MIN_SUCCESS_COUNT before promotion."""
    from app.services.memory_curator import MIN_SUCCESS_COUNT_FOR_PROPAGATION
    # Below threshold → REVIEW
    r_low = curator.evaluate("vector_cache", 0.95, True, False, False,
                              success_count=MIN_SUCCESS_COUNT_FOR_PROPAGATION - 1)
    assert r_low.decision == CurationDecision.REVIEW
    # At threshold → ACCEPT
    r_ok = curator.evaluate("vector_cache", 0.95, True, False, False,
                             success_count=MIN_SUCCESS_COUNT_FOR_PROPAGATION)
    assert r_ok.decision == CurationDecision.ACCEPT

@test
def curator_corpus_health_detects_bad_patterns():
    """Health audit must flag entries with >50% failure rate."""
    entries = [
        {"fingerprint": "abc", "success_count": 1, "failure_count": 9, "confidence": 0.9},
        {"fingerprint": "def", "success_count": 9, "failure_count": 1, "confidence": 0.95},
        {"fingerprint": "ghi", "success_count": 5, "failure_count": 5, "confidence": 0.8},
    ]
    health = curator.evaluate_corpus_health(entries)
    assert health["total_entries"] == 3
    assert 0.0 <= health["health_score"] <= 1.0
    assert health["unhealthy_count"] >= 1

@test
def curator_revert_signal_quarantines():
    """Revert signal must set quarantine flag."""
    signal = curator.evaluate_revert_signal("fp123", "broke everything", "session-1")
    assert signal["quarantine"] == True
    assert signal["notify_admin"] == True
    assert signal["recalculate_confidence"] == True


# ════════════════════════════════════════════════════════════════════════════
# SUITE E: ACTIVE LEARNING LOOP
# ════════════════════════════════════════════════════════════════════════════
suite("E. ACTIVE LEARNING LOOP — Safe Feedback Processing")

from app.services.active_learning import ActiveLearningLoop

@test
async def learning_accept_strengthens_memory():
    """Accepted fix must call update on memory repo."""
    memory_mock = AsyncMock()
    cache_mock  = AsyncMock()
    curator_mock = MemoryCurator()

    loop = ActiveLearningLoop(memory_mock, cache_mock, curator_mock)
    result = await loop.process_feedback(
        session_id="sess-1",
        fingerprint="fp" + "0" * 62,
        outcome="accepted",
        patch="pip install sqlalchemy",
        source_layer="rule",
        confidence=1.0,
        error_category="dependency",
        user_id="user-123",
        db=None,  # no DB in unit test
    )
    assert result["outcome"] == "accepted"
    assert len(result["actions_taken"]) >= 1

@test
async def learning_revert_quarantines():
    """Reverted fix must trigger quarantine signal."""
    memory_mock = AsyncMock()
    cache_mock  = AsyncMock()
    curator_mock = MemoryCurator()

    loop = ActiveLearningLoop(memory_mock, cache_mock, curator_mock)
    result = await loop.process_feedback(
        session_id="sess-2",
        fingerprint="fp" + "1" * 62,
        outcome="reverted",
        patch="some bad patch",
        source_layer="rule",
        confidence=0.95,
        error_category="dependency",
        user_id="user-456",
        rejection_reason="broke the build",
        db=None,
    )
    assert result["outcome"] == "reverted"
    assert any("quarantine" in a.lower() or "curator" in a.lower()
               for a in result["actions_taken"])

@test
def learning_no_training_from_low_confidence():
    """Training samples must not be generated for low-confidence fixes."""
    loop = ActiveLearningLoop(None, None, None)
    result = loop.generate_training_sample(
        "fp123", "traceback", "bad patch", "accepted", "rule", 0.5
    )
    assert result is None, f"Low confidence must return None, got: {result}"

@test
def learning_no_training_from_llm_without_approval():
    """LLM fixes must never become training data without human approval."""
    loop = ActiveLearningLoop(None, None, None)
    for layer in ("local_llm", "anthropic_llm"):
        result = loop.generate_training_sample(
            "fp123", "traceback", "some fix", "accepted", layer, 0.95
        )
        assert result is None, f"{layer} fixes must not auto-generate training data, got: {result}"

@test
def learning_good_rule_fix_generates_training_sample():
    """High-confidence rule fix → valid training sample."""
    loop = ActiveLearningLoop(None, None, None)
    sample = loop.generate_training_sample(
        "fp123abc", "Traceback:\nModuleNotFoundError: No module named 'redis'",
        "pip install redis", "accepted", "rule", 0.98
    )
    assert sample is not None
    assert "messages" in sample
    assert len(sample["messages"]) == 3
    assert sample["messages"][0]["role"] == "system"
    assert "pip install redis" in sample["messages"][2]["content"]
    assert sample["metadata"]["source_layer"] == "rule"


# ════════════════════════════════════════════════════════════════════════════
# SUITE F: SCAN TOOL
# ════════════════════════════════════════════════════════════════════════════
suite("F. CLI SCAN TOOL — Repo Pattern Detection")

from sdk.autofix_scan import RepoScanner, format_findings_terminal
import tempfile, pathlib

@test
def scan_detects_bare_env_var_access():
    """os.environ[KEY] without .get() must be flagged."""
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "app.py").write_text('import os\nurl = os.environ["DATABASE_URL"]\n')
        scanner = RepoScanner(p, threshold=0.80)
        findings = scanner.scan()
        env_findings = [f for f in findings if f["check"] == "env_vars"]
        assert len(env_findings) >= 1
        assert env_findings[0]["error_type"] == "KeyError"
        assert "DATABASE_URL" in env_findings[0]["error_message"]

@test
def scan_detects_syntax_error():
    """Syntax errors in any file must be found."""
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "broken.py").write_text("def foo(\n    pass\n")
        scanner = RepoScanner(p, threshold=0.80)
        findings = scanner.scan()
        syntax_findings = [f for f in findings if f["check"] == "syntax"]
        assert len(syntax_findings) >= 1
        assert syntax_findings[0]["error_type"] == "SyntaxError"

@test
def scan_skips_venv_dirs():
    """Virtual environment directories must be ignored."""
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        venv = p / ".venv" / "lib"
        venv.mkdir(parents=True)
        (venv / "bad.py").write_text('import os\nos.environ["SECRET"]\n')
        # Main app is clean
        (p / "app.py").write_text('x = 1\n')
        scanner = RepoScanner(p, threshold=0.80)
        findings = scanner.scan()
        # Should not find the .venv file
        for f in findings:
            assert ".venv" not in f["file"], "Must skip .venv directory"

@test
def scan_respects_threshold():
    """Findings below threshold must be filtered out."""
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "app.py").write_text('import os\nos.environ["KEY"]\n')
        # Very high threshold → might filter env var findings (0.88 confidence)
        scanner_strict = RepoScanner(p, threshold=0.99)
        scanner_loose  = RepoScanner(p, threshold=0.50)
        strict_count = len(scanner_strict.scan())
        loose_count  = len(scanner_loose.scan())
        assert strict_count <= loose_count, "Higher threshold must not increase findings"

@test
def scan_gives_fix_hint_for_every_finding():
    """Every finding must include an actionable fix hint."""
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)
        (p / "app.py").write_text('import os\nos.environ["DB_URL"]\n')
        scanner = RepoScanner(p, threshold=0.50)
        findings = scanner.scan()
        for f in findings:
            assert f.get("fix_hint"), f"Finding has no fix_hint: {f}"
            assert len(f["fix_hint"]) > 5

@test
def scan_format_terminal_output_no_crash():
    """Terminal formatter must handle empty and non-empty findings."""
    empty_output = format_findings_terminal([], pathlib.Path("."))
    assert "No fixable" in empty_output

    findings = [
        {"file": "app.py", "line": 5, "check": "env_vars",
         "error_type": "KeyError", "error_message": "'DB_URL'",
         "confidence": 0.88, "fix_hint": "os.environ.get('DB_URL', '')",
         "apply_mode": "suggest_only"},
    ]
    result = format_findings_terminal(findings, pathlib.Path("."))
    assert "app.py" in result
    assert "KeyError" in result


# ════════════════════════════════════════════════════════════════════════════
# SUITE G: TRUST INTEGRATION
# ════════════════════════════════════════════════════════════════════════════
suite("G. TRUST INTEGRATION — End-to-End Safety")

@test
def trust_complete_pipeline_rule_hit():
    """Full trust pipeline: rule hit → gate → explain → curator."""
    from app.services.confidence_gate import ConfidenceGate, ApplyMode
    from app.services.explainability import ExplainabilityEngine
    from app.services.memory_curator import MemoryCurator, CurationDecision

    gate_svc = ConfidenceGate()
    exp_svc  = ExplainabilityEngine()
    cur_svc  = MemoryCurator()

    patch      = "pip install sqlalchemy"
    confidence = 1.0
    source     = "rule"
    category   = "dependency"
    error_type = "ModuleNotFoundError"
    key_term   = "sqlalchemy"

    # Step 1: Gate decision
    decision = gate_svc.evaluate(
        patch, confidence, source, category, error_type,
        key_term=key_term, validation_passed=True, org_auto_apply_enabled=True,
    )
    assert decision.mode == ApplyMode.SAFE_AUTO_APPLY

    # Step 2: Explanation
    exp = exp_svc.explain(
        error_type, category, f"No module named '{key_term}'",
        key_term, patch, confidence, source,
        rule_id="RULE-001", apply_mode=decision.mode.value,
        refused_changes=decision.refused_changes,
    )
    assert exp.root_cause
    assert exp.ci_headline
    assert exp.pr_markdown

    # Step 3: Curator
    curation = cur_svc.evaluate(source, confidence, True, False, False, 0)
    assert curation.decision == CurationDecision.ACCEPT

@test
def trust_complete_pipeline_llm_hit():
    """LLM hit must ALWAYS fail the gate and go to human review."""
    gate_svc = ConfidenceGate()
    cur_svc  = MemoryCurator()

    decision = gate_svc.evaluate(
        "def fix(): ...",  # complex semantic change
        0.92, "anthropic_llm", "semantic", "RuntimeError",
        validation_passed=True, org_auto_apply_enabled=True,
    )
    assert decision.mode != ApplyMode.SAFE_AUTO_APPLY

    curation = cur_svc.evaluate("anthropic_llm", 0.92, True, False, False, 0)
    assert curation.decision in (CurationDecision.REVIEW,)

@test
def trust_revert_signal_poisons_no_further_entries():
    """A revert for fingerprint X must not affect fingerprint Y."""
    cur_svc = MemoryCurator()

    signal_x = cur_svc.evaluate_revert_signal("fpXXX", "broke prod", "sess-x")
    signal_y = cur_svc.evaluate_revert_signal("fpYYY", "wrong fix", "sess-y")

    assert signal_x["fingerprint"] == "fpXXX"
    assert signal_y["fingerprint"] == "fpYYY"
    # They should be independent
    assert signal_x["fingerprint"] != signal_y["fingerprint"]


# ════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    all_ok = summary()
    sys.exit(0 if all_ok else 1)
