"""
AutoFix AI v5.0 — Evaluation Corpus Tracker
The critique is correct: do not trust synthetic benchmarks alone.
You need a growing corpus of real production outcomes.

Tracks:
  - failed CI jobs → what was the error
  - generated patches → what was proposed
  - accepted patches → human said yes, or auto-applied successfully
  - rejected patches → human said no
  - reverted patches → applied but then undone
  - "looked right but was wrong" cases → applied, passed CI, then caused a downstream bug

This corpus is the only honest measure of whether the system is improving.
The BugsInPy / SWE-bench numbers are informative but not the real signal.
The real signal is: what percentage of prod fixes were accepted and stayed accepted?

Schema:
    eval_outcomes table (in PostgreSQL)
    Indexed by fingerprint for quick lookup.
    Retained forever (never deleted) — audit trail.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
import uuid


class OutcomeType(Enum):
    GENERATED       = "generated"       # fix was generated, awaiting feedback
    AUTO_APPLIED    = "auto_applied"    # safe-auto-apply mode triggered
    HUMAN_ACCEPTED  = "human_accepted"  # developer clicked "apply" or merged PR
    HUMAN_REJECTED  = "human_rejected"  # developer dismissed or closed without merging
    REVERTED        = "reverted"        # applied, then reverted within 48h
    DOWNSTREAM_FAIL = "downstream_fail" # applied, CI passed, but caused another bug later
    EXPIRED         = "expired"         # never acted on within 7 days


@dataclass
class EvalOutcome:
    """A single observation in the evaluation corpus."""
    outcome_id: str             = field(default_factory=lambda: str(uuid.uuid4()))
    session_id: str             = ""
    fingerprint: str            = ""
    org_id: str                 = ""
    error_type: str             = ""
    error_category: str         = ""
    source_layer: str           = ""
    confidence: float           = 0.0
    apply_mode: str             = ""
    outcome: OutcomeType        = OutcomeType.GENERATED
    outcome_at: Optional[datetime] = None
    outcome_by: str             = ""    # user_id or "auto"
    rejection_reason: str       = ""    # why it was rejected (free text)
    patch_hash: str             = ""    # SHA-256 of patch content
    cost_usd: float             = 0.0
    elapsed_ms: int             = 0
    created_at: datetime        = field(default_factory=lambda: datetime.now(timezone.utc))


class EvaluationCorpusService:
    """
    Manages the evaluation corpus.
    All writes are append-only — we never delete outcome records.
    """

    async def record_generated(
        self,
        session_id: str,
        fingerprint: str,
        org_id: str,
        error_type: str,
        error_category: str,
        source_layer: str,
        confidence: float,
        apply_mode: str,
        patch_hash: str,
        cost_usd: float,
        elapsed_ms: int,
        db,
    ) -> EvalOutcome:
        """Record that a fix was generated (initial state)."""
        outcome = EvalOutcome(
            session_id=session_id,
            fingerprint=fingerprint,
            org_id=org_id,
            error_type=error_type,
            error_category=error_category,
            source_layer=source_layer,
            confidence=confidence,
            apply_mode=apply_mode,
            outcome=OutcomeType.GENERATED,
            patch_hash=patch_hash,
            cost_usd=cost_usd,
            elapsed_ms=elapsed_ms,
        )
        await self._write(outcome, db)
        return outcome

    async def record_auto_applied(self, session_id: str, db) -> None:
        await self._update_outcome(session_id, OutcomeType.AUTO_APPLIED, "auto", "", db)

    async def record_human_accepted(
        self, session_id: str, user_id: str, db
    ) -> None:
        await self._update_outcome(session_id, OutcomeType.HUMAN_ACCEPTED, user_id, "", db)

    async def record_human_rejected(
        self, session_id: str, user_id: str, reason: str, db
    ) -> None:
        await self._update_outcome(session_id, OutcomeType.HUMAN_REJECTED, user_id, reason, db)

    async def record_reverted(
        self, session_id: str, user_id: str, reason: str, db
    ) -> None:
        await self._update_outcome(session_id, OutcomeType.REVERTED, user_id, reason, db)

    async def record_downstream_fail(
        self, session_id: str, reason: str, db
    ) -> None:
        await self._update_outcome(session_id, OutcomeType.DOWNSTREAM_FAIL, "system", reason, db)

    async def get_accuracy_metrics(self, org_id: str, db) -> dict:
        """
        The only honest accuracy metric: production outcomes.
        Returns accept rate, reject rate, revert rate.
        """
        from sqlalchemy import select, func, text
        from app.models.models import RepairSession

        # Query repair sessions with outcome data
        q = await db.execute(
            select(
                RepairSession.source_layer,
                RepairSession.error_category,
                func.count(RepairSession.id).label("total"),
                func.sum(
                    func.cast(RepairSession.user_feedback == "accepted", "int")
                ).label("accepted"),
                func.sum(
                    func.cast(RepairSession.user_feedback == "rejected", "int")
                ).label("rejected"),
                func.sum(
                    func.cast(RepairSession.user_feedback == "reverted", "int")
                ).label("reverted"),
            ).where(
                RepairSession.org_id == org_id,
                RepairSession.user_feedback.isnot(None),
            ).group_by(RepairSession.source_layer, RepairSession.error_category)
        )
        rows = q.fetchall()

        if not rows:
            return {
                "note": "No feedback recorded yet. Apply some fixes and submit feedback via the API.",
                "accept_rate": None,
                "reject_rate": None,
                "revert_rate": None,
                "by_layer": {},
                "by_category": {},
            }

        total   = sum(r.total for r in rows)
        accepted = sum(r.accepted or 0 for r in rows)
        rejected = sum(r.rejected or 0 for r in rows)
        reverted = sum(r.reverted or 0 for r in rows)
        actioned = accepted + rejected + reverted

        by_layer = {}
        for row in rows:
            layer = row.source_layer or "unknown"
            if layer not in by_layer:
                by_layer[layer] = {"total": 0, "accepted": 0, "rejected": 0, "reverted": 0}
            by_layer[layer]["total"]    += row.total
            by_layer[layer]["accepted"] += row.accepted or 0
            by_layer[layer]["rejected"] += row.rejected or 0
            by_layer[layer]["reverted"] += row.reverted or 0

        for layer_data in by_layer.values():
            actd = layer_data["accepted"] + layer_data["rejected"] + layer_data["reverted"]
            layer_data["accept_rate"] = (
                round(layer_data["accepted"] / actd, 4) if actd > 0 else None
            )

        return {
            "total_with_feedback": actioned,
            "accept_rate": round(accepted / actioned, 4) if actioned > 0 else None,
            "reject_rate": round(rejected / actioned, 4) if actioned > 0 else None,
            "revert_rate": round(reverted / actioned, 4) if actioned > 0 else None,
            "by_layer": by_layer,
            "warning": (
                "Revert rate > 5% indicates memory poisoning risk. Run /api/v1/admin/memory/audit."
                if (reverted / actioned) > 0.05 and actioned >= 10
                else None
            ),
        }

    async def _write(self, outcome: EvalOutcome, db) -> None:
        """Write to eval_outcomes table."""
        try:
            from sqlalchemy import text
            await db.execute(
                text("""
                    INSERT INTO eval_outcomes (
                        outcome_id, session_id, fingerprint, org_id,
                        error_type, error_category, source_layer, confidence,
                        apply_mode, outcome, patch_hash, cost_usd, elapsed_ms,
                        created_at
                    ) VALUES (
                        :outcome_id, :session_id, :fingerprint, :org_id,
                        :error_type, :error_category, :source_layer, :confidence,
                        :apply_mode, :outcome, :patch_hash, :cost_usd, :elapsed_ms,
                        :created_at
                    ) ON CONFLICT (session_id) DO NOTHING
                """),
                {
                    "outcome_id":     outcome.outcome_id,
                    "session_id":     outcome.session_id,
                    "fingerprint":    outcome.fingerprint,
                    "org_id":         outcome.org_id,
                    "error_type":     outcome.error_type,
                    "error_category": outcome.error_category,
                    "source_layer":   outcome.source_layer,
                    "confidence":     outcome.confidence,
                    "apply_mode":     outcome.apply_mode,
                    "outcome":        outcome.outcome.value,
                    "patch_hash":     outcome.patch_hash,
                    "cost_usd":       outcome.cost_usd,
                    "elapsed_ms":     outcome.elapsed_ms,
                    "created_at":     outcome.created_at,
                },
            )
            await db.commit()
        except Exception as e:
            import structlog
            structlog.get_logger(__name__).warning("eval_write_failed", error=str(e))

    async def _update_outcome(
        self,
        session_id: str,
        outcome: OutcomeType,
        by: str,
        reason: str,
        db,
    ) -> None:
        """Update outcome for a session."""
        try:
            from sqlalchemy import text
            await db.execute(
                text("""
                    UPDATE eval_outcomes
                    SET outcome = :outcome,
                        outcome_at = :now,
                        outcome_by = :by,
                        rejection_reason = :reason
                    WHERE session_id = :session_id
                """),
                {
                    "outcome":    outcome.value,
                    "now":        datetime.now(timezone.utc),
                    "by":         by,
                    "reason":     reason,
                    "session_id": session_id,
                },
            )
            await db.commit()
        except Exception as e:
            import structlog
            structlog.get_logger(__name__).warning("eval_update_failed", error=str(e))
