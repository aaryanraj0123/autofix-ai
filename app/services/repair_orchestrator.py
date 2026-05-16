"""
AutoFix AI v5.0 — Repair Orchestrator (Production-wired)
5-tier pipeline fully wired with:
  - CI Repair Scope (checks before any work)
  - Confidence Gate (decides apply mode)
  - Explainability Engine (generates developer explanation)
  - Memory Curator (safe-write guard)
  - PR Commenter (posts to GitHub PR)
  - Loop detection (same patch twice → abort)
"""
from __future__ import annotations
import asyncio
import hashlib
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any, Optional

import structlog

from app.core.config import settings
from app.services.fingerprinting import ParsedError, fingerprint_from_traceback
from app.services.rule_engine import RuleEngine
from app.services.cache_service import CacheService
from app.services.memory_service import MemoryService
from app.services.llm_service import LLMService
from app.services.sandbox import SandboxService
from app.services.embedding_service import EmbeddingService

# Trust layer — wired in production
from app.services.ci_repair_scope import CIRepairScope, RepairCategory
from app.services.confidence_gate import ConfidenceGate, ApplyMode
from app.services.explainability import ExplainabilityEngine
from app.services.memory_curator import MemoryCurator, CurationDecision

log = structlog.get_logger(__name__)

# Singletons (stateless, safe to share)
_scope_checker  = CIRepairScope()
_gate           = ConfidenceGate()
_explainer      = ExplainabilityEngine()
_curator        = MemoryCurator()


# ── SSE Event ─────────────────────────────────────────────────────────────────
@dataclass
class RepairEvent:
    event_type: str
    payload: dict[str, Any]
    session_id: str | None = None

    def to_sse(self) -> str:
        import json
        data = {"event": self.event_type, "session_id": self.session_id, **self.payload}
        return f"event: {self.event_type}\ndata: {json.dumps(data)}\n\n"


# ── Repair Request ─────────────────────────────────────────────────────────────
@dataclass
class RepairRequest:
    traceback_text: str
    repo_path: str | None = None
    repo_url: str | None = None
    commit_sha: str | None = None
    branch: str | None = None
    org_id: str | None = None
    user_id: str | None = None
    github_repo: str | None = None
    github_pr_number: int | None = None
    github_run_id: str | None = None
    github_token: str | None = None    # for posting PR comments
    validation_level: str = "basic"
    allow_auto_apply: bool = False     # default FALSE — explicit opt-in required
    org_auto_apply_enabled: bool = False


# ── Orchestrator ──────────────────────────────────────────────────────────────
class RepairOrchestrator:
    """
    5-tier repair pipeline.
    Every repair goes through: scope → fingerprint → cache → rule → vector → LLM
    Every result goes through: gate → explain → curator → learn → pr_comment
    """

    def __init__(
        self,
        rule_engine: RuleEngine,
        cache_service: CacheService,
        memory_service: MemoryService,
        llm_service: LLMService,
        sandbox_service: SandboxService,
        embedding_service: EmbeddingService,
    ):
        self.rules   = rule_engine
        self.cache   = cache_service
        self.memory  = memory_service
        self.llm     = llm_service
        self.sandbox = sandbox_service
        self.embedder = embedding_service
        self._seen_patch_hashes: set[str] = set()

    async def repair(
        self,
        request: RepairRequest,
        session_id: str | None = None,
    ) -> AsyncGenerator[RepairEvent, None]:
        """Async generator — yields SSE events as the repair progresses."""
        session_id = session_id or str(uuid.uuid4())
        start_ms   = _now_ms()
        total_cost = 0.0
        self._seen_patch_hashes = set()

        def evt(event_type: str, **payload) -> RepairEvent:
            return RepairEvent(event_type=event_type, payload=payload, session_id=session_id)

        yield evt("REPAIR_STARTED", session_id=session_id,
                  org_id=request.org_id, validation_level=request.validation_level,
                  has_repo=bool(request.repo_path))

        # ── Parse traceback ───────────────────────────────────────────────────
        try:
            fingerprint, parsed = fingerprint_from_traceback(request.traceback_text)
        except Exception as e:
            log.error("traceback_parse_failed", error=str(e))
            yield evt("REPAIR_FAILED", reason="parse_error", message=str(e))
            return

        yield evt("FINGERPRINT_COMPUTED",
                  fingerprint=fingerprint[:16] + "...",
                  error_type=parsed.error_type,
                  error_category=parsed.error_category,
                  key_term=parsed.key_term)

        # ── SCOPE CHECK (gate before any work) ────────────────────────────────
        scope_decision = _scope_checker.classify(parsed.error_value, parsed.error_type)
        yield evt("SCOPE_CHECKED",
                  in_scope=scope_decision.in_scope,
                  category=scope_decision.category.value,
                  reason=scope_decision.out_of_scope_reason or "")

        if not scope_decision.in_scope:
            # Post terse out-of-scope status to PR if available
            await self._post_out_of_scope_pr_comment(request, parsed, scope_decision)
            async for e in self._emit_result(
                evt, session_id, "out_of_scope", None, None, 0.0, 0, 0.0,
                f"Out of scope ({scope_decision.out_of_scope_reason}): {parsed.error_type}",
                {}, start_ms, apply_mode="suggest_only"
            ):
                yield e
            return

        # ── TIER 0: L1 Redis exact-match cache ───────────────────────────────
        cached = await self.cache.get_fix(fingerprint)
        if cached and cached.confidence >= settings.LLM_CONFIDENCE_THRESHOLD:
            yield evt("CACHE_HIT", tier=0, source="l1_redis",
                      confidence=cached.confidence, elapsed_ms=_elapsed(start_ms))
            validation = await self._validate(request, cached.patch)
            gate_decision = _gate.evaluate(
                cached.patch, cached.confidence, "l1_cache",
                scope_decision.category.value, parsed.error_type,
                key_term=parsed.key_term, validation_passed=validation["passed"],
                org_auto_apply_enabled=request.org_auto_apply_enabled,
            )
            explanation = _explainer.explain(
                parsed.error_type, scope_decision.category.value, parsed.error_value,
                parsed.key_term, cached.patch, cached.confidence, "l1_cache",
                apply_mode=gate_decision.mode.value,
            )
            await self._post_pr_comment(request, parsed, cached.patch, cached.confidence,
                                        "l1_cache", gate_decision, explanation, session_id)
            async for e in self._emit_result(
                evt, session_id,
                "fixed" if validation["passed"] else "failed",
                "l1_cache", cached.patch, cached.confidence, 0, 0.0,
                explanation.ci_headline, validation, start_ms,
                apply_mode=gate_decision.mode.value,
                explanation_struct=explanation.structured,
            ):
                yield e
            return

        # ── TIER 1: Rule Engine ───────────────────────────────────────────────
        rule_result = await self.rules.evaluate(parsed)
        if rule_result:
            yield evt("RULE_HIT", tier=1, rule_id=rule_result.rule_id,
                      rule_name=rule_result.name, confidence=rule_result.confidence,
                      elapsed_ms=_elapsed(start_ms))

            validation = await self._validate(request, rule_result.patch)
            gate_decision = _gate.evaluate(
                rule_result.patch, rule_result.confidence, "rule",
                scope_decision.category.value, parsed.error_type,
                key_term=parsed.key_term, validation_passed=validation["passed"],
                org_auto_apply_enabled=request.org_auto_apply_enabled,
            )
            explanation = _explainer.explain(
                parsed.error_type, scope_decision.category.value, parsed.error_value,
                parsed.key_term, rule_result.patch, rule_result.confidence, "rule",
                rule_id=rule_result.rule_id, rule_name=rule_result.name,
                apply_mode=gate_decision.mode.value,
                refused_changes=gate_decision.refused_changes,
            )

            # Curated learn
            if validation["passed"]:
                await self._curated_learn(fingerprint, parsed, rule_result.patch,
                                          "rule", rule_result.confidence, session_id)

            await self._post_pr_comment(request, parsed, rule_result.patch,
                                        rule_result.confidence, "rule",
                                        gate_decision, explanation, session_id)

            async for e in self._emit_result(
                evt, session_id,
                "fixed" if validation["passed"] else "validation_failed",
                "rule", rule_result.patch, rule_result.confidence, 0, 0.0,
                explanation.ci_headline, validation, start_ms,
                apply_mode=gate_decision.mode.value,
                explanation_struct=explanation.structured,
            ):
                yield e
            return

        # ── TIER 2: Auto-format (ruff, black) ─────────────────────────────────
        if parsed.error_category in ("syntax", "import_error", "lint"):
            auto_result = await self.sandbox.autoformat(request.repo_path, parsed.error_category)
            if auto_result and auto_result.passed:
                yield evt("AUTOFORMAT_HIT", tier=2, elapsed_ms=_elapsed(start_ms))
                await self._curated_learn(fingerprint, parsed, auto_result.patch,
                                          "autoformat", 0.90, session_id)
                gate_decision = _gate.evaluate(
                    auto_result.patch, 0.90, "rule",  # autoformat treated as rule-tier
                    scope_decision.category.value, parsed.error_type,
                    validation_passed=True, org_auto_apply_enabled=request.org_auto_apply_enabled,
                )
                explanation = _explainer.explain(
                    parsed.error_type, scope_decision.category.value, parsed.error_value,
                    parsed.key_term, auto_result.patch, 0.90, "autoformat",
                    apply_mode=gate_decision.mode.value,
                )
                await self._post_pr_comment(request, parsed, auto_result.patch,
                                            0.90, "autoformat", gate_decision, explanation, session_id)
                async for e in self._emit_result(
                    evt, session_id, "fixed", "autoformat", auto_result.patch,
                    0.90, 0, 0.0, explanation.ci_headline, {"passed": True}, start_ms,
                    apply_mode=gate_decision.mode.value,
                ):
                    yield e
                return

        # ── TIER 3: pgvector Second Brain ─────────────────────────────────────
        yield evt("VECTOR_SEARCH_STARTED", tier=3)
        try:
            embedding = await self.embedder.embed_error(parsed.error_type, parsed.error_value)
            wiki_pages = await self.memory.get_relevant_wiki_pages(parsed)
            similar_fixes = await self.memory.vector_search(
                embedding=embedding, error_type=parsed.error_type,
                org_id=request.org_id, threshold=settings.VECTOR_SIMILARITY_THRESHOLD,
            )
        except Exception as e:
            log.warning("vector_search_failed", error=str(e))
            similar_fixes, wiki_pages = [], []

        if similar_fixes:
            best = similar_fixes[0]
            sim = float(getattr(best, "similarity", 0))
            yield evt("VECTOR_HIT", tier=3, similarity=sim,
                      confidence=float(best.confidence), elapsed_ms=_elapsed(start_ms))

            if sim >= settings.VECTOR_AUTO_APPLY_THRESHOLD:
                validation = await self._validate(request, best.fix_code)
                gate_decision = _gate.evaluate(
                    best.fix_code, float(best.confidence), "vector_cache",
                    scope_decision.category.value, parsed.error_type,
                    validation_passed=validation["passed"],
                    org_auto_apply_enabled=request.org_auto_apply_enabled,
                )
                explanation = _explainer.explain(
                    parsed.error_type, scope_decision.category.value, parsed.error_value,
                    parsed.key_term, best.fix_code, float(best.confidence), "vector_cache",
                    similarity=sim, success_count=getattr(best, "success_count", 0),
                    apply_mode=gate_decision.mode.value,
                )
                await self._post_pr_comment(request, parsed, best.fix_code,
                                            float(best.confidence), "vector_cache",
                                            gate_decision, explanation, session_id)
                async for e in self._emit_result(
                    evt, session_id,
                    "fixed" if validation["passed"] else "failed",
                    "vector_cache", best.fix_code, float(best.confidence), 0, 0.0,
                    explanation.ci_headline, validation if isinstance(validation, dict) else {},
                    start_ms, apply_mode=gate_decision.mode.value,
                ):
                    yield e
                return

        # ── TIER 4+5: LLM (local first, Anthropic fallback) ──────────────────
        yield evt("LLM_STARTED", tier=4, model=self._model_name())
        context = await self._build_repo_context(request.repo_path, parsed) if request.repo_path else ""
        history: list[dict] = []

        for iteration in range(1, settings.LLM_MAX_ITERATIONS + 1):
            yield evt("ITERATION_START", iteration=iteration,
                      max=settings.LLM_MAX_ITERATIONS)
            try:
                llm_resp = await self.llm.generate_patch(
                    parsed=parsed,
                    traceback_text=request.traceback_text,
                    repo_context=context,
                    wiki_context=wiki_pages,
                    failed_attempts=history,
                    iteration=iteration,
                )
            except Exception as e:
                log.error("llm_generate_failed", error=str(e))
                break

            total_cost += llm_resp.cost_usd
            source_layer = "local_llm" if "local" in llm_resp.model_used.lower() else "anthropic_llm"

            # Loop detection
            ph = _hash_patch(llm_resp.patch)
            if ph in self._seen_patch_hashes:
                yield evt("LOOP_DETECTED", iteration=iteration, patch_hash=ph)
                async for e in self._emit_result(
                    evt, session_id, "loop_detected", source_layer, llm_resp.patch,
                    llm_resp.confidence, iteration, total_cost,
                    "Repair loop detected — same patch generated twice",
                    {}, start_ms, apply_mode="suggest_only",
                ):
                    yield e
                return
            self._seen_patch_hashes.add(ph)

            yield evt("PATCH_GENERATED", iteration=iteration, confidence=llm_resp.confidence,
                      cost_usd=llm_resp.cost_usd, model=llm_resp.model_used)

            validation = await self._validate(request, llm_resp.patch)
            yield evt("VALIDATION_RESULT", **validation)

            if validation["passed"] and llm_resp.confidence >= settings.LLM_CONFIDENCE_THRESHOLD:
                # LLM patches: gate always returns REVIEW or SUGGEST_ONLY
                gate_decision = _gate.evaluate(
                    llm_resp.patch, llm_resp.confidence, source_layer,
                    scope_decision.category.value, parsed.error_type,
                    validation_passed=True,
                    org_auto_apply_enabled=False,  # LLM never auto-applies
                )
                explanation = _explainer.explain(
                    parsed.error_type, scope_decision.category.value, parsed.error_value,
                    parsed.key_term, llm_resp.patch, llm_resp.confidence, source_layer,
                    cost_usd=llm_resp.cost_usd, apply_mode=gate_decision.mode.value,
                )
                await self._post_pr_comment(request, parsed, llm_resp.patch,
                                            llm_resp.confidence, source_layer,
                                            gate_decision, explanation, session_id)

                # LLM writes only go to memory after curator review
                curation = _curator.evaluate(
                    source_layer=source_layer,
                    confidence=llm_resp.confidence,
                    validation_passed=True,
                    was_reverted=False,
                )
                if curation.decision == CurationDecision.ACCEPT:
                    await self._curated_learn(fingerprint, parsed, llm_resp.patch,
                                              source_layer, llm_resp.confidence, session_id,
                                              skip_curator=True)

                async for e in self._emit_result(
                    evt, session_id, "fixed", source_layer, llm_resp.patch,
                    llm_resp.confidence, iteration, total_cost,
                    explanation.ci_headline, validation, start_ms,
                    apply_mode=gate_decision.mode.value,
                    explanation_struct=explanation.structured,
                ):
                    yield e
                return

            history.append({"iteration": iteration, "patch": llm_resp.patch,
                            "failure": validation.get("failure_reason", "low_confidence")})

        # All tiers exhausted
        yield evt("REPAIR_COMPLETE", status="failed", source_layer=None, patch=None,
                  confidence=0.0, iterations=settings.LLM_MAX_ITERATIONS, llm_cost_usd=total_cost,
                  total_elapsed_ms=_elapsed(start_ms), apply_mode="suggest_only",
                  explanation="No valid patch found after all tiers exhausted.")
        yield evt("HEARTBEAT", done=True)

    # ── Helpers ───────────────────────────────────────────────────────────────
    def _model_name(self) -> str:
        return settings.LOCAL_MODEL_NAME if settings.LLM_PREFER_LOCAL else settings.ANTHROPIC_MODEL

    async def _validate(self, request: RepairRequest, patch: str) -> dict[str, Any]:
        if not request.repo_path:
            return {"passed": True, "checks": {"syntax": True}, "failure_reason": None}
        result = await self.sandbox.validate(
            repo_path=request.repo_path, patch=patch, level=request.validation_level,
        )
        return {
            "passed": result.passed,
            "checks": result.checks,
            "failure_reason": result.failure_reason,
            "stdout": result.stdout[:2000] if hasattr(result, "stdout") and result.stdout else "",
        }

    async def _build_repo_context(self, repo_path: str | None, parsed: ParsedError) -> str:
        if not repo_path:
            return ""
        try:
            from app.services.context_builder import ContextBuilder
            return await ContextBuilder(repo_path).build_context(parsed, token_budget=4096)
        except Exception as e:
            log.warning("context_build_failed", error=str(e))
            return ""

    async def _curated_learn(
        self, fingerprint: str, parsed: ParsedError, patch: str,
        source_layer: str, confidence: float, session_id: str,
        skip_curator: bool = False,
    ) -> None:
        """Persist fix — only if memory curator approves."""
        if not skip_curator:
            decision = _curator.evaluate(
                source_layer=source_layer, confidence=confidence,
                validation_passed=True, was_reverted=False,
            )
            if decision.decision != CurationDecision.ACCEPT:
                log.info("curator_rejected_learn", reason=decision.message,
                         layer=source_layer, conf=confidence)
                return
        try:
            await self.cache.set_fix(fingerprint, patch, confidence)
            await self.memory.upsert_fix(
                fingerprint=fingerprint, error_type=parsed.error_type,
                error_category=parsed.error_category,
                error_message_template=parsed.error_value_normalized,
                fix_code=patch, fix_description=f"Fix for {parsed.error_type}",
                source_layer=source_layer, confidence=confidence,
                packages=[parsed.package] if parsed.package else [],
                source_session_id=session_id,
            )
            await self.memory.maybe_create_wiki_page(parsed, patch, session_id)
        except Exception as e:
            log.error("learn_failed", error=str(e))

    async def _post_pr_comment(
        self, request: RepairRequest, parsed: ParsedError, patch: str,
        confidence: float, source_layer: str, gate_decision, explanation, session_id: str,
    ) -> None:
        """Post PR comment if GitHub context is available."""
        if not request.github_repo or not request.github_pr_number or not request.github_token:
            return
        try:
            from app.services.pr_commenter import PRCommenter, RepairSummary
            commenter = PRCommenter(request.github_token, request.github_repo)
            repair_summary = RepairSummary(
                session_id=session_id,
                error_type=parsed.error_type,
                error_value=parsed.error_value[:200],
                error_category=parsed.error_category or "unknown",
                root_cause=explanation.root_cause,
                patch=patch,
                confidence=confidence,
                source_layer=source_layer,
                apply_mode=gate_decision.mode.value,
                cost_usd=0.0,
                elapsed_ms=0,
                refused_changes=gate_decision.refused_changes,
                was_auto_applied=(gate_decision.mode.value == "safe_auto_apply"),
            )
            await commenter.post_or_update_comment(request.github_pr_number, repair_summary)
        except Exception as e:
            log.warning("pr_comment_failed", error=str(e))

    async def _post_out_of_scope_pr_comment(
        self, request: RepairRequest, parsed: ParsedError, scope_decision
    ) -> None:
        if not request.github_repo or not request.github_pr_number or not request.github_token:
            return
        try:
            from app.services.pr_commenter import PRCommenter
            commenter = PRCommenter(request.github_token, request.github_repo)
            await commenter.post_out_of_scope_comment(
                request.github_pr_number,
                parsed.error_type,
                scope_decision.out_of_scope_reason or "Not in v1 scope",
                "",
            )
        except Exception as e:
            log.warning("out_of_scope_comment_failed", error=str(e))

    async def _emit_result(
        self, evt_factory, session_id: str, status: str, source_layer: str | None,
        patch: str | None, confidence: float, iterations: int, cost_usd: float,
        explanation: str, validation: dict, start_ms: float,
        apply_mode: str = "suggest_only",
        explanation_struct: dict | None = None,
    ) -> AsyncGenerator[RepairEvent, None]:
        yield evt_factory("REPAIR_COMPLETE", **{
            "status": status,
            "source_layer": source_layer,
            "patch": patch,
            "confidence": confidence,
            "iterations": iterations,
            "llm_cost_usd": cost_usd,
            "total_elapsed_ms": _elapsed(start_ms),
            "explanation": explanation,
            "apply_mode": apply_mode,
            "validation": validation,
            "explanation_detail": explanation_struct or {},
        })
        yield evt_factory("HEARTBEAT", done=True)


# ── Utilities ─────────────────────────────────────────────────────────────────
def _now_ms() -> float:
    return time.perf_counter() * 1000.0

def _elapsed(start_ms: float) -> int:
    return int(time.perf_counter() * 1000.0 - start_ms)

def _hash_patch(patch: str) -> str:
    return hashlib.sha256(patch.encode()).hexdigest()[:16]
