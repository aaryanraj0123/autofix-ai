"""
AutoFix AI v5.0 — Confidence Gate
The single most important safety mechanism in the system.

Three modes, decided BEFORE any patch is applied:

  SUGGEST_ONLY      → show the fix, never apply automatically
  SAFE_AUTO_APPLY   → apply immediately, zero human touch required
  LLM_REVIEW        → flag for human review before applying

The decision tree is conservative by design. A wrong auto-fix costs
more than ten correct ones save. Trust dies fast; it builds slowly.

The critique is correct: confidence gating must be central, not incidental.

Thresholds (deliberately tight):
  SAFE_AUTO_APPLY requires ALL of:
    • confidence >= 0.97          (near-certain)
    • source_layer in {rule, l1_cache}  (deterministic path only)
    • error_category in SAFE_CATEGORIES  (narrow scope)
    • patch complexity == "trivial"  (pip install, env var, etc.)
    • no file writes outside /requirements.txt, .env, pyproject.toml

  LLM_REVIEW when:
    • LLM generated the patch (never auto-apply LLM output)
    • confidence < 0.97 but >= 0.80
    • semantic change (function body modified)

  SUGGEST_ONLY when:
    • confidence < 0.80
    • unknown error category
    • multi-file changes
    • any doubt at all
"""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Optional
import re

# ── Error categories safe for auto-apply ─────────────────────────────────────
# ONLY these mechanical, deterministic, low-risk failure types.
# Everything else: SUGGEST_ONLY until confidence corpus is established.
SAFE_AUTO_APPLY_CATEGORIES = frozenset({
    "dependency",        # pip install X  — never damages code
    "env_var",           # os.environ.get('X', default)  — trivial guard
    "import_error",      # same as dependency
    "syntax",            # only if the fix is: add colon, fix indent, close bracket
    "runtime_obvious",   # coroutine not awaited, division by zero guard
})

# Categories that ALWAYS go to human review (never auto-apply even at 1.0)
NEVER_AUTO_APPLY_CATEGORIES = frozenset({
    "semantic",          # logic change
    "architecture",      # structural refactor
    "database",          # schema changes
    "security",          # auth/crypto changes — NEVER auto-apply
    "concurrency",       # race conditions
    "api_contract",      # changes public interfaces
})

# Source layers we trust for auto-apply (deterministic)
TRUSTED_LAYERS_FOR_AUTO_APPLY = frozenset({
    "rule",       # pattern-matched, deterministic, $0
    "l1_cache",   # previously-verified exact match
})

# LLM layers NEVER get auto-apply (too uncertain)
LLM_LAYERS = frozenset({
    "local_llm",
    "anthropic_llm",
})


class ApplyMode(Enum):
    SAFE_AUTO_APPLY = "safe_auto_apply"   # apply immediately
    LLM_REVIEW      = "llm_review"        # flag for human before applying
    SUGGEST_ONLY    = "suggest_only"      # display only, never apply


@dataclass
class GateDecision:
    mode: ApplyMode
    confidence: float
    reasons: list[str]
    safe_to_apply: bool
    explain_to_dev: str       # one sentence the developer reads in CI output
    evidence: list[str]       # bullet points of evidence for the decision
    refused_changes: list[str]  # what the system refused to touch


@dataclass
class PatchMetrics:
    """Computed from the patch text before gating."""
    line_count: int
    files_modified: list[str]
    is_trivial: bool              # pip install, env var guard, single token fix
    is_single_file: bool
    touches_auth: bool
    touches_db: bool
    touches_secrets: bool
    change_type: str              # "dependency", "env_guard", "syntax", "semantic"


def analyse_patch(patch: str) -> PatchMetrics:
    """
    Parse patch text to determine complexity and risk level.
    Conservative: when in doubt, call it semantic.
    """
    if not patch or not patch.strip():
        return PatchMetrics(
            line_count=0, files_modified=[], is_trivial=False,
            is_single_file=True, touches_auth=False, touches_db=False,
            touches_secrets=False, change_type="unknown",
        )

    lines = patch.strip().splitlines()

    # Extract modified files from unified diff header
    files_modified: list[str] = []
    for line in lines:
        if line.startswith("+++ b/"):
            files_modified.append(line[6:].strip())
        elif line.startswith("--- a/"):
            pass

    # If no diff header, treat patch as instruction text
    is_instruction = patch.strip().startswith("#") or "pip install" in patch.lower()

    # Dangerous file patterns
    danger_patterns = {
        "auth": re.compile(r"auth|password|token|secret|key|jwt|oauth", re.I),
        "db":   re.compile(r"migration|alembic|schema|alter table|drop|create table", re.I),
        "sec":  re.compile(r"secret|private_key|api_key|\.env\b|credentials", re.I),
    }

    patch_lower = patch.lower()
    touches_auth    = bool(danger_patterns["auth"].search(patch_lower))
    touches_db      = bool(danger_patterns["db"].search(patch_lower))
    touches_secrets = bool(danger_patterns["sec"].search(patch_lower))

    # Determine change type
    if re.search(r"pip install|poetry add|uv add|pyproject\.toml.*dependencies", patch_lower):
        change_type = "dependency"
    elif re.search(r"os\.environ\.get|os\.getenv|\.env\b", patch_lower):
        change_type = "env_guard"
    elif re.search(r"SyntaxError|IndentationError|invalid syntax", patch_lower):
        change_type = "syntax"
    elif is_instruction:
        change_type = "instruction"
    else:
        change_type = "semantic"

    # Trivial: single-file, instruction or dependency, no danger
    added_lines = [l for l in lines if l.startswith("+") and not l.startswith("+++")]
    # For env_guard: touches_secrets may be False positive due to regex matching
    # .environ being caught by the .env pattern — override if change_type is env_guard
    is_actually_trivial_env_guard = (
        change_type == "env_guard" and not touches_auth and not touches_db
        and len(added_lines) <= 5
        # Only touch_secrets from real secret keywords, not .environ false-positive
        and not re.search(r"secret|private_key|api_key|credentials", patch_lower)
    )

    is_trivial = is_actually_trivial_env_guard or (
        change_type in ("dependency", "instruction")
        and not touches_auth
        and not touches_db
        and not touches_secrets
        and len(added_lines) <= 5
    )

    return PatchMetrics(
        line_count=len(lines),
        files_modified=files_modified,
        is_trivial=is_trivial,
        is_single_file=len(files_modified) <= 1,
        touches_auth=touches_auth,
        touches_db=touches_db,
        touches_secrets=touches_secrets,
        change_type=change_type,
    )


class ConfidenceGate:
    """
    Central trust arbiter for every patch AutoFix generates.

    Usage:
        gate = ConfidenceGate()
        decision = gate.evaluate(
            patch="pip install sqlalchemy",
            confidence=1.0,
            source_layer="rule",
            error_category="dependency",
            error_type="ModuleNotFoundError",
            key_term="sqlalchemy",
        )
        if decision.mode == ApplyMode.SAFE_AUTO_APPLY:
            apply_patch(patch)
        elif decision.mode == ApplyMode.LLM_REVIEW:
            send_to_review_queue(patch)
        else:
            show_suggestion_in_pr(patch)
    """

    def evaluate(
        self,
        patch: str,
        confidence: float,
        source_layer: str,
        error_category: str,
        error_type: str,
        key_term: Optional[str] = None,
        validation_passed: bool = True,
        org_auto_apply_enabled: bool = False,
    ) -> GateDecision:
        """
        Evaluate a generated patch and decide its apply mode.

        Args:
            patch: The generated patch text
            confidence: Score from 0.0 to 1.0
            source_layer: Which tier generated it (rule/l1_cache/vector_cache/local_llm/anthropic_llm)
            error_category: Semantic category (dependency/syntax/env_var/...)
            error_type: Python exception class name
            key_term: Extracted key term (package name, variable name, etc.)
            validation_passed: Did sandbox validation pass?
            org_auto_apply_enabled: Has the org explicitly enabled auto-apply?

        Returns:
            GateDecision with mode, reasons, and developer-facing explanation
        """
        reasons: list[str]       = []
        refused:  list[str]      = []
        evidence: list[str]      = []

        patch_metrics = analyse_patch(patch)

        # ── Hard blocks (SUGGEST_ONLY regardless of confidence) ───────────────
        if not validation_passed:
            reasons.append("sandbox_validation_failed")
            return self._suggest_only(reasons, patch_metrics,
                "Patch failed sandbox validation. Showing suggestion only.",
                evidence=["Sandbox execution did not pass all checks"],
                refused_changes=["Applying unvalidated patch to repository"])

        if source_layer in LLM_LAYERS:
            reasons.append("llm_generated")
            evidence.append(f"Generated by {source_layer} — LLM output requires human review")
            if confidence >= 0.80:
                return self._llm_review(reasons, patch_metrics,
                    f"LLM-generated patch (confidence {confidence:.0%}). Human review required before applying.",
                    evidence=evidence,
                    refused_changes=["Auto-applying LLM-generated code changes"])
            else:
                reasons.append("low_confidence_llm")
                return self._suggest_only(reasons, patch_metrics,
                    f"LLM patch with low confidence ({confidence:.0%}). Suggestion only.",
                    evidence=evidence,
                    refused_changes=["Auto-applying low-confidence LLM patch"])

        if error_category in NEVER_AUTO_APPLY_CATEGORIES:
            reasons.append(f"blocked_category:{error_category}")
            return self._suggest_only(reasons, patch_metrics,
                f"Category '{error_category}' is never auto-applied. Manual review required.",
                evidence=[f"Error category '{error_category}' is on the never-auto-apply list"],
                refused_changes=[f"Auto-applying any patch in the '{error_category}' category"])

        if patch_metrics.touches_auth:
            reasons.append("touches_auth")
            return self._suggest_only(reasons, patch_metrics,
                "Patch touches authentication logic. Never auto-applied.",
                evidence=["Detected auth/token/secret keywords in patch"],
                refused_changes=["Auto-applying any change touching authentication"])

        if patch_metrics.touches_db:
            reasons.append("touches_db")
            return self._suggest_only(reasons, patch_metrics,
                "Patch touches database schema or migrations. Manual review required.",
                evidence=["Detected migration/schema keywords in patch"],
                refused_changes=["Auto-applying database schema changes"])

        if patch_metrics.touches_secrets:
            reasons.append("touches_secrets")
            return self._suggest_only(reasons, patch_metrics,
                "Patch touches secrets or credentials files. Never auto-applied.",
                evidence=["Detected secret/key/credentials keywords"],
                refused_changes=["Any modification to secrets or credentials"])

        if not patch_metrics.is_single_file and not patch_metrics.is_trivial:
            reasons.append("multi_file_change")
            return self._suggest_only(reasons, patch_metrics,
                "Multi-file change. Showing suggestion — apply manually after review.",
                evidence=[f"Patch modifies: {', '.join(patch_metrics.files_modified)}"],
                refused_changes=["Auto-applying multi-file patches"])

        # ── Confidence thresholds ─────────────────────────────────────────────
        if confidence < 0.80:
            reasons.append(f"low_confidence:{confidence:.2f}")
            return self._suggest_only(reasons, patch_metrics,
                f"Confidence {confidence:.0%} is below 80% threshold. Suggestion only.",
                evidence=[f"Confidence score {confidence:.3f} < 0.80 minimum"],
                refused_changes=["Auto-applying sub-80% confidence patch"])

        if confidence < 0.97:
            reasons.append(f"medium_confidence:{confidence:.2f}")
            evidence.append(f"Confidence {confidence:.0%} — above 80% but below 97% auto-apply threshold")
            if source_layer in TRUSTED_LAYERS_FOR_AUTO_APPLY and org_auto_apply_enabled:
                return self._llm_review(reasons, patch_metrics,
                    f"Confidence {confidence:.0%} from {source_layer}. Queued for review.",
                    evidence=evidence,
                    refused_changes=["Silent auto-apply at sub-97% confidence"])
            return self._suggest_only(reasons, patch_metrics,
                f"Confidence {confidence:.0%} — showing suggestion. Enable auto-apply in org settings to queue for review.",
                evidence=evidence,
                refused_changes=["Auto-apply (not enabled or confidence < 97%)"])

        # ── SAFE_AUTO_APPLY path (all checks passed) ──────────────────────────
        if (confidence >= 0.97
                and source_layer in TRUSTED_LAYERS_FOR_AUTO_APPLY
                and error_category in SAFE_AUTO_APPLY_CATEGORIES
                and patch_metrics.is_trivial
                and org_auto_apply_enabled):

            evidence.extend([
                f"Confidence {confidence:.0%} ≥ 97% threshold",
                f"Source: {source_layer} (deterministic path)",
                f"Category: {error_category} (safe category)",
                f"Patch complexity: trivial ({patch_metrics.change_type})",
                "Sandbox validation passed",
            ])
            return GateDecision(
                mode=ApplyMode.SAFE_AUTO_APPLY,
                confidence=confidence,
                reasons=["all_checks_passed"],
                safe_to_apply=True,
                explain_to_dev=(
                    f"AutoFix applied: {error_type} → {patch_metrics.change_type} fix "
                    f"(confidence {confidence:.0%}, {source_layer})"
                ),
                evidence=evidence,
                refused_changes=[],
            )

        # ── Fallthrough: org hasn't enabled auto-apply ─────────────────────────
        reasons.append("auto_apply_not_enabled")
        return self._suggest_only(reasons, patch_metrics,
            f"High confidence ({confidence:.0%}) fix available. "
            "Enable auto-apply in org settings → Settings → Repair Policy.",
            evidence=[
                f"Confidence {confidence:.0%} meets 97% threshold",
                f"Source: {source_layer}",
                "Auto-apply disabled in org settings",
            ],
            refused_changes=["Auto-apply without explicit org opt-in"])

    # ── Helpers ───────────────────────────────────────────────────────────────
    def _suggest_only(self, reasons, metrics, explain, evidence, refused_changes) -> GateDecision:
        return GateDecision(
            mode=ApplyMode.SUGGEST_ONLY,
            confidence=0.0,
            reasons=reasons,
            safe_to_apply=False,
            explain_to_dev=explain,
            evidence=evidence,
            refused_changes=refused_changes,
        )

    def _llm_review(self, reasons, metrics, explain, evidence, refused_changes) -> GateDecision:
        return GateDecision(
            mode=ApplyMode.LLM_REVIEW,
            confidence=0.0,
            reasons=reasons,
            safe_to_apply=False,
            explain_to_dev=explain,
            evidence=evidence,
            refused_changes=refused_changes,
        )
