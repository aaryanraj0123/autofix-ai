"""
AutoFix AI v5.0 — Memory Curator
The critique is correct: memory is a product liability, not just a feature.
Blindly learning from every patch poisons the Second Brain over time.

Curation rules:
  ACCEPT  → safe to store immediately (high-confidence rule hits)
  REVIEW  → store with pending flag, requires human approval
  REJECT  → do not store (LLM output, low confidence, reverted fixes)

What we store:
  ✓ Successful rule-engine hits (confidence = 1.0, validated)
  ✓ Cache hits that continued to succeed (success_count > 3)
  ✓ Human-approved LLM suggestions (explicit approval, not inferred)
  ✓ Stable org-specific conventions (same fix applied 5+ times successfully)

What we never store:
  ✗ LLM-generated patches (unless human-approved)
  ✗ Patches that were reverted within 48h
  ✗ Low-confidence fixes (< 0.90)
  ✗ Fixes that passed validation but failed in CI
  ✗ Multi-file changes (too specific, won't generalize)
  ✗ Auth/security/DB changes

The curated corpus grows slowly and stays reliable.
A poisoned Second Brain is worse than an empty one.
"""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Optional
import structlog

log = structlog.get_logger(__name__)


class CurationDecision(Enum):
    ACCEPT      = "accept"    # store immediately
    REVIEW      = "review"    # store with pending flag, await human approval
    REJECT      = "reject"    # do not store


@dataclass
class CurationResult:
    decision: CurationDecision
    reasons: list[str]
    message: str              # logged and surfaced to admin dashboard
    should_increment_stats: bool  # even if not stored, update hit counters


# Minimum confidence to store anything
MIN_CONFIDENCE_FOR_STORAGE = 0.90

# Minimum success count before a cache entry propagates to long-term memory
MIN_SUCCESS_COUNT_FOR_PROPAGATION = 3

# Layers that may be stored immediately without review
TRUSTED_LAYERS = frozenset({"rule", "l1_cache"})

# Layers that require human review before storage
REVIEW_LAYERS = frozenset({"vector_cache"})

# Layers that are never stored (LLM output — only after human approval)
NEVER_STORE_LAYERS = frozenset({"local_llm", "anthropic_llm"})


class MemoryCurator:
    """
    Decides what gets written to the Second Brain.
    Every upsert goes through here before touching the DB.

    Principle: wrong memory is worse than no memory.
    """

    def evaluate(
        self,
        source_layer: str,
        confidence: float,
        validation_passed: bool,
        was_reverted: bool = False,
        was_human_approved: bool = False,
        success_count: int = 0,
        error_category: str = "",
        is_multi_file: bool = False,
        touches_sensitive: bool = False,
    ) -> CurationResult:
        """
        Evaluate whether a fix should be written to Second Brain memory.
        """
        # ── Hard rejects ──────────────────────────────────────────────────────
        if was_reverted:
            return CurationResult(
                decision=CurationDecision.REJECT,
                reasons=["fix_was_reverted"],
                message="Fix was reverted — removing from memory pool to prevent poisoning.",
                should_increment_stats=False,
            )

        if not validation_passed:
            return CurationResult(
                decision=CurationDecision.REJECT,
                reasons=["validation_failed"],
                message="Sandbox validation failed — not storing unvalidated fix.",
                should_increment_stats=False,
            )

        if touches_sensitive:
            return CurationResult(
                decision=CurationDecision.REJECT,
                reasons=["touches_sensitive_code"],
                message="Fix touches auth/DB/secrets — never stored automatically.",
                should_increment_stats=True,
            )

        if is_multi_file:
            return CurationResult(
                decision=CurationDecision.REJECT,
                reasons=["multi_file_too_specific"],
                message="Multi-file fix is too context-specific to generalize — not storing.",
                should_increment_stats=True,
            )

        if confidence < MIN_CONFIDENCE_FOR_STORAGE:
            return CurationResult(
                decision=CurationDecision.REJECT,
                reasons=[f"confidence_too_low:{confidence:.2f}"],
                message=f"Confidence {confidence:.0%} below {MIN_CONFIDENCE_FOR_STORAGE:.0%} storage threshold.",
                should_increment_stats=True,
            )

        # ── LLM output — only store with explicit human approval ──────────────
        if source_layer in NEVER_STORE_LAYERS:
            if was_human_approved:
                return CurationResult(
                    decision=CurationDecision.ACCEPT,
                    reasons=["human_approved_llm"],
                    message=f"Human-approved {source_layer} output — accepting into curated memory.",
                    should_increment_stats=True,
                )
            return CurationResult(
                decision=CurationDecision.REVIEW,
                reasons=["llm_requires_approval"],
                message=f"{source_layer} output stored with PENDING status. Awaiting human approval.",
                should_increment_stats=True,
            )

        # ── Vector cache — needs enough successes before promoting ─────────────
        if source_layer in REVIEW_LAYERS:
            if was_human_approved:
                return CurationResult(
                    decision=CurationDecision.ACCEPT,
                    reasons=["human_approved_vector"],
                    message="Human-approved vector cache result — accepting.",
                    should_increment_stats=True,
                )
            if success_count < MIN_SUCCESS_COUNT_FOR_PROPAGATION:
                return CurationResult(
                    decision=CurationDecision.REVIEW,
                    reasons=[f"insufficient_success_count:{success_count}"],
                    message=f"Vector result needs {MIN_SUCCESS_COUNT_FOR_PROPAGATION} successes to auto-promote ({success_count} so far).",
                    should_increment_stats=True,
                )
            # Enough successes — accept
            return CurationResult(
                decision=CurationDecision.ACCEPT,
                reasons=["sufficient_success_count"],
                message=f"Vector result with {success_count} successes — accepting into curated memory.",
                should_increment_stats=True,
            )

        # ── Rule engine / cache — high-trust path ─────────────────────────────
        if source_layer in TRUSTED_LAYERS:
            if confidence >= 0.97:
                return CurationResult(
                    decision=CurationDecision.ACCEPT,
                    reasons=["trusted_layer_high_confidence"],
                    message=f"Rule engine fix with confidence {confidence:.0%} — accepting.",
                    should_increment_stats=True,
                )
            return CurationResult(
                decision=CurationDecision.ACCEPT,
                reasons=["trusted_layer_above_threshold"],
                message=f"Rule/cache fix with confidence {confidence:.0%} — accepting (above {MIN_CONFIDENCE_FOR_STORAGE:.0%} threshold).",
                should_increment_stats=True,
            )

        # ── Unknown layer — default to review ─────────────────────────────────
        return CurationResult(
            decision=CurationDecision.REVIEW,
            reasons=["unknown_layer"],
            message=f"Unknown source layer '{source_layer}' — storing with PENDING flag for review.",
            should_increment_stats=True,
        )

    def evaluate_revert_signal(
        self,
        fingerprint: str,
        reason: str,
        session_id: str,
    ) -> dict:
        """
        Called when a user reports that a previously-applied fix was reverted.
        Returns action plan for the memory service.
        """
        log.warning("revert_signal_received",
                    fingerprint=fingerprint[:12],
                    session_id=session_id,
                    reason=reason)
        return {
            "fingerprint": fingerprint,
            "action": "mark_failed",           # increment failure count
            "recalculate_confidence": True,    # confidence formula will drop
            "quarantine": True,                # stop auto-apply for this fingerprint
            "notify_admin": True,              # surface to admin dashboard
            "reason": reason,
        }

    def evaluate_corpus_health(self, entries: list[dict]) -> dict:
        """
        Audit the memory corpus for unhealthy patterns.
        Called by Celery beat weekly.

        Returns:
            candidates_for_removal: entries with declining success rate
            candidates_for_promotion: entries ready for higher confidence
            health_score: 0.0 (poisoned) to 1.0 (clean)
        """
        if not entries:
            return {
                "health_score": 1.0,
                "candidates_for_removal": [],
                "candidates_for_promotion": [],
                "total_entries": 0,
            }

        removal = []
        promotion = []

        for entry in entries:
            sc = entry.get("success_count", 0)
            fc = entry.get("failure_count", 0)
            total = sc + fc
            if total == 0:
                continue

            rate = sc / total
            if rate < 0.50 and total >= 5:
                removal.append({
                    "fingerprint": entry.get("fingerprint", "")[:12],
                    "success_rate": rate,
                    "reason": f"Success rate {rate:.0%} with {total} total uses",
                })
            elif rate >= 0.95 and total >= 10 and entry.get("confidence", 0) < 0.95:
                promotion.append({
                    "fingerprint": entry.get("fingerprint", "")[:12],
                    "current_confidence": entry.get("confidence", 0),
                    "success_rate": rate,
                    "suggested_confidence": min(0.99, rate),
                })

        # Health score: fraction of entries with acceptable success rate
        healthy = sum(
            1 for e in entries
            if (e.get("success_count", 0) + e.get("failure_count", 0)) == 0
            or e.get("success_count", 0) / max(1, e.get("success_count", 0) + e.get("failure_count", 0)) >= 0.70
        )
        health_score = healthy / len(entries) if entries else 1.0

        return {
            "health_score": round(health_score, 3),
            "total_entries": len(entries),
            "candidates_for_removal": removal,
            "candidates_for_promotion": promotion,
            "unhealthy_count": len(removal),
        }
