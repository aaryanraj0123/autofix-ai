"""
AutoFix AI v5.0 — Active Learning Loop
Converts human feedback into better repair patterns.
The only safe learning loop: slow, curated, human-gated.

Signals:
  ACCEPT  → strengthen this pattern (increment success_count)
  REJECT  → weaken this pattern (increment failure_count)
  REVERT  → quarantine fingerprint, alert admin, recalculate confidence
  APPROVE_FOR_MEMORY → human manually approves LLM suggestion for storage

The loop runs as a Celery task triggered by feedback events.
It never modifies the rule engine directly — that's manual review.
It only updates memory entry confidence scores and flags.
"""
from __future__ import annotations
import hashlib
import json
from datetime import datetime, timezone
from typing import Optional

import structlog

log = structlog.get_logger(__name__)


class ActiveLearningLoop:
    """
    Processes feedback signals and updates memory confidence.
    Called by the feedback API endpoint and the outbox processor.
    """

    def __init__(self, memory_repo, cache_service, curator):
        self._memory = memory_repo
        self._cache  = cache_service
        self._curator = curator

    async def process_feedback(
        self,
        session_id: str,
        fingerprint: str,
        outcome: str,  # "accepted" | "rejected" | "reverted"
        patch: str,
        source_layer: str,
        confidence: float,
        error_category: str,
        user_id: str,
        rejection_reason: str = "",
        db=None,
    ) -> dict:
        """
        Main entry point for processing user feedback.
        Returns action summary.
        """
        actions = []

        if outcome == "accepted":
            actions.extend(await self._on_accept(
                fingerprint, patch, source_layer, confidence, error_category, db
            ))
        elif outcome == "rejected":
            actions.extend(await self._on_reject(
                fingerprint, patch, rejection_reason, db
            ))
        elif outcome == "reverted":
            actions.extend(await self._on_revert(
                fingerprint, patch, rejection_reason, user_id, db
            ))

        log.info("active_learning_processed",
                 session_id=session_id,
                 fingerprint=fingerprint[:12],
                 outcome=outcome,
                 actions=len(actions))

        return {
            "session_id": session_id,
            "outcome": outcome,
            "actions_taken": actions,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    async def _on_accept(
        self,
        fingerprint: str,
        patch: str,
        source_layer: str,
        confidence: float,
        error_category: str,
        db,
    ) -> list[str]:
        """
        Accepted fix: strengthen the pattern.
        For rule/cache hits: increment success_count.
        For LLM hits: store with pending status (still needs curator approval).
        """
        actions = []

        # Update memory entry confidence
        if db:
            try:
                from sqlalchemy import update, select
                from app.models.models import MemoryEntry

                result = await db.execute(
                    select(MemoryEntry).where(
                        MemoryEntry.fingerprint == fingerprint
                    )
                )
                entry = result.scalar_one_or_none()

                if entry:
                    entry.success_count += 1
                    entry.total_uses += 1
                    entry.last_used_at = datetime.now(timezone.utc)
                    # Recalculate confidence
                    from app.services.memory_service import MemoryService
                    svc = MemoryService()
                    entry.confidence = svc._compute_confidence(
                        entry.success_count,
                        entry.failure_count,
                        entry.last_used_at,
                        entry.total_uses,
                    )
                    await db.commit()
                    actions.append(f"memory_confidence_increased:{entry.confidence:.3f}")
            except Exception as e:
                log.warning("accept_memory_update_failed", error=str(e))

        # Invalidate L1 cache entry to force re-fetch with new confidence
        try:
            await self._cache.invalidate(fingerprint)
            actions.append("cache_invalidated_for_refresh")
        except Exception:
            pass

        # If this was an LLM suggestion, check if it should now be promoted
        if source_layer in ("local_llm", "anthropic_llm"):
            actions.append("llm_suggestion_flagged_for_curator_review")

        return actions

    async def _on_reject(
        self,
        fingerprint: str,
        patch: str,
        reason: str,
        db,
    ) -> list[str]:
        """
        Rejected fix: weaken the pattern. Do not remove — track the decline.
        """
        actions = []

        if db:
            try:
                from sqlalchemy import select
                from app.models.models import MemoryEntry

                result = await db.execute(
                    select(MemoryEntry).where(
                        MemoryEntry.fingerprint == fingerprint
                    )
                )
                entry = result.scalar_one_or_none()

                if entry:
                    entry.failure_count += 1
                    entry.total_uses += 1
                    # Recalculate confidence (will decrease)
                    from app.services.memory_service import MemoryService
                    svc = MemoryService()
                    entry.confidence = svc._compute_confidence(
                        entry.success_count,
                        entry.failure_count,
                        entry.last_used_at,
                        entry.total_uses,
                    )
                    await db.commit()
                    actions.append(f"memory_confidence_decreased:{entry.confidence:.3f}")
            except Exception as e:
                log.warning("reject_memory_update_failed", error=str(e))

        # Invalidate cache so rejected pattern isn't served again immediately
        try:
            await self._cache.invalidate(fingerprint)
            actions.append("cache_invalidated")
        except Exception:
            pass

        return actions

    async def _on_revert(
        self,
        fingerprint: str,
        patch: str,
        reason: str,
        user_id: str,
        db,
    ) -> list[str]:
        """
        Reverted fix: this is the most serious signal.
        Quarantine the fingerprint immediately.
        Alert admin dashboard.
        Trigger memory health audit.
        """
        actions = []

        if db:
            try:
                from sqlalchemy import select
                from app.models.models import MemoryEntry

                result = await db.execute(
                    select(MemoryEntry).where(
                        MemoryEntry.fingerprint == fingerprint
                    )
                )
                entry = result.scalar_one_or_none()

                if entry:
                    # Significant confidence penalty
                    entry.failure_count += 3  # revert counts triple
                    entry.total_uses += 1
                    entry.human_rejected = True  # quarantine

                    from app.services.memory_service import MemoryService
                    svc = MemoryService()
                    entry.confidence = svc._compute_confidence(
                        entry.success_count,
                        entry.failure_count,
                        entry.last_used_at,
                        entry.total_uses,
                    )
                    await db.commit()
                    actions.append("memory_entry_quarantined")
                    actions.append(f"confidence_penalized:{entry.confidence:.3f}")
            except Exception as e:
                log.error("revert_quarantine_failed", error=str(e))

        # Clear from all cache tiers
        try:
            await self._cache.invalidate(fingerprint)
            actions.append("cache_cleared_all_tiers")
        except Exception:
            pass

        # Get curator revert signal
        revert_signal = self._curator.evaluate_revert_signal(
            fingerprint=fingerprint,
            reason=reason,
            session_id=fingerprint,
        )
        actions.append(f"curator_alert:{revert_signal['action']}")

        log.error("fix_reverted",
                  fingerprint=fingerprint[:12],
                  reason=reason,
                  user_id=user_id)

        return actions

    def generate_training_sample(
        self,
        fingerprint: str,
        traceback: str,
        patch: str,
        outcome: str,
        source_layer: str,
        confidence: float,
    ) -> Optional[dict]:
        """
        Convert an accepted fix into a training sample for fine-tuning.
        Only generates for accepted fixes with high confidence.
        LLM-generated patches require human approval before becoming training data.
        """
        if outcome != "accepted":
            return None
        if confidence < 0.90:
            return None
        if source_layer in ("local_llm", "anthropic_llm"):
            # LLM suggestions can become training data only after human approval
            return None

        return {
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are AutoFix AI. Given a Python error, output a minimal repair JSON: "
                        '{"patch": "...", "explanation": "...", "confidence": 0.9}. '
                        "Output JSON only."
                    ),
                },
                {
                    "role": "user",
                    "content": f"## Python Error\n```\n{traceback[:2000]}\n```\n\nGenerate the repair.",
                },
                {
                    "role": "assistant",
                    "content": json.dumps({
                        "patch": patch,
                        "explanation": f"Accepted fix (source: {source_layer})",
                        "confidence": confidence,
                    }),
                },
            ],
            "metadata": {
                "fingerprint": fingerprint[:16],
                "source_layer": source_layer,
                "confidence": confidence,
                "outcome": outcome,
                "origin": "production_feedback",
            },
        }
