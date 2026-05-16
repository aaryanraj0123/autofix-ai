"""
AutoFix AI v5.0 — CI Repair Scope
The product is: "fix failed builds before a human opens the laptop."

This module defines the ONLY failure types AutoFix v1 will attempt.
Everything else → SUGGEST_ONLY, no auto-apply, no LLM call.

Philosophy:
  - "boring, narrow, trusted" beats "clever, broad, exciting"
  - A single wrong auto-fix destroys trust faster than 10 good ones build it
  - The moat is cheap + fast + deterministic, not "smart AI"

Scope (5 categories, Python only):
  1. dependency     — pip install X (ModuleNotFoundError, ImportError)
  2. env_var        — os.environ.get() guards (KeyError on env vars)
  3. lint           — ruff/flake8/black failures (auto-fixable formatting)
  4. config_drift   — requirements.txt / pyproject.toml mismatch
  5. obvious_test   — fixture missing, collection error, trivial assertion

Out of scope (v1):
  - Semantic logic errors
  - Architecture/refactoring
  - Type errors (complex generics)
  - Database migrations
  - Auth/security code
  - Multi-file semantic changes

When to add a new category:
  1. At least 50 accepted fixes in production corpus
  2. Success rate > 85% on test set
  3. No reverts in first 30 days
  4. Human review of every case before auto-apply enabled
"""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Optional
import re


class RepairCategory(Enum):
    DEPENDENCY   = "dependency"     # pip install X
    ENV_VAR      = "env_var"        # os.environ.get() guards
    LINT         = "lint"           # ruff/flake8/black auto-fixes
    CONFIG_DRIFT = "config_drift"   # requirements.txt mismatch
    OBVIOUS_TEST = "obvious_test"   # fixture missing, collection error
    OUT_OF_SCOPE = "out_of_scope"   # everything else → suggest only


# Confidence required for each category to even attempt a fix
MIN_CONFIDENCE: dict[RepairCategory, float] = {
    RepairCategory.DEPENDENCY:   0.95,   # very high — we know exactly what to do
    RepairCategory.ENV_VAR:      0.90,   # high — simple guard pattern
    RepairCategory.LINT:         0.99,   # near-certain — ruff knows what to fix
    RepairCategory.CONFIG_DRIFT: 0.85,   # good — but deps can be complex
    RepairCategory.OBVIOUS_TEST: 0.88,   # good — test fixups can go wrong
    RepairCategory.OUT_OF_SCOPE: 0.0,    # never attempt
}

# Threshold for safe auto-apply (without human confirmation)
AUTO_APPLY_THRESHOLD: dict[RepairCategory, float] = {
    RepairCategory.DEPENDENCY:   0.97,   # same as gate global threshold
    RepairCategory.ENV_VAR:      0.97,
    RepairCategory.LINT:         0.99,   # lint fixes are deterministic
    RepairCategory.CONFIG_DRIFT: 0.0,    # never auto-apply (too risky)
    RepairCategory.OBVIOUS_TEST: 0.0,    # never auto-apply v1
    RepairCategory.OUT_OF_SCOPE: 0.0,
}

# Human-readable descriptions for CI output
CATEGORY_DESCRIPTION: dict[RepairCategory, str] = {
    RepairCategory.DEPENDENCY:   "Missing Python package",
    RepairCategory.ENV_VAR:      "Missing environment variable",
    RepairCategory.LINT:         "Lint/format violation",
    RepairCategory.CONFIG_DRIFT: "Dependency version mismatch",
    RepairCategory.OBVIOUS_TEST: "Test collection/fixture error",
    RepairCategory.OUT_OF_SCOPE: "Complex error (out of scope for v1)",
}


@dataclass
class ScopeDecision:
    category: RepairCategory
    in_scope: bool
    min_confidence: float
    auto_apply_threshold: float
    description: str
    out_of_scope_reason: Optional[str] = None


# ── Scope detection patterns ──────────────────────────────────────────────────
_PATTERNS = {
    RepairCategory.DEPENDENCY: [
        re.compile(r"ModuleNotFoundError: No module named '([^']+)'", re.I),
        re.compile(r"ImportError: cannot import name '([^']+)' from '([^']+)'", re.I),
        re.compile(r"ImportError: No module named '([^']+)'", re.I),
        re.compile(r"cannot import '([^']+)'", re.I),
    ],
    RepairCategory.ENV_VAR: [
        re.compile(r"KeyError: '([A-Z][A-Z_0-9]{2,})'"),
        re.compile(r"KeyError: \"([A-Z][A-Z_0-9]{2,})\""),
        re.compile(r"EnvironmentError: '([A-Z_]+)' is not set"),
    ],
    RepairCategory.LINT: [
        re.compile(r"ruff check.*--fix", re.I),
        re.compile(r"(E\d{3}|W\d{3}|F\d{3}): ", re.I),  # PEP8 codes
        re.compile(r"black would reformat", re.I),
        re.compile(r"isort would reorder", re.I),
        re.compile(r"flake8.*error", re.I),
    ],
    RepairCategory.CONFIG_DRIFT: [
        re.compile(r"Could not find a version that satisfies the requirement", re.I),
        re.compile(r"No matching distribution found for", re.I),
        re.compile(r"VersionConflict: .+ requires .+, but you have", re.I),
        re.compile(r"Package .+ requires Python .+", re.I),
    ],
    RepairCategory.OBVIOUS_TEST: [
        re.compile(r"ERROR collecting (.+\.py)", re.I),
        re.compile(r"fixture '([^']+)' not found", re.I),
        re.compile(r"ERRORS\s+.*conftest", re.I),
        re.compile(r"ImportError while importing test module", re.I),
        re.compile(r"pytest\.collect\.Collector", re.I),
    ],
}

# Patterns that indicate OUT OF SCOPE (never attempt these)
_OUT_OF_SCOPE_PATTERNS = [
    (re.compile(r"AttributeError:.+method|function", re.I), "Logic/API error"),
    (re.compile(r"TypeError: .+argument", re.I),            "Type mismatch (may be complex)"),
    (re.compile(r"RecursionError", re.I),                   "Recursion error (algorithmic)"),
    (re.compile(r"MemoryError", re.I),                      "Memory error (infrastructure)"),
    (re.compile(r"FAILED .+ - assert", re.I),              "Assertion failure (semantic)"),
    (re.compile(r"alembic|migration|schema", re.I),         "Database migration"),
    (re.compile(r"ssl|certificate|tls", re.I),              "SSL/TLS (security)"),
    (re.compile(r"permission denied|access denied", re.I),  "Permissions (infrastructure)"),
]


class CIRepairScope:
    """
    Determines if a CI failure is within scope for AutoFix v1 repair.
    Called before any rule engine evaluation or LLM call.
    """

    def classify(
        self,
        error_text: str,
        error_type: str = "",
        source_layer: str = "rule",
    ) -> ScopeDecision:
        """
        Classify a CI failure into a repair category.
        Returns ScopeDecision with category and thresholds.
        """
        combined = f"{error_type}: {error_text}" if error_type else error_text

        # Check out-of-scope first (hard blocks)
        for pattern, reason in _OUT_OF_SCOPE_PATTERNS:
            if pattern.search(combined):
                return ScopeDecision(
                    category=RepairCategory.OUT_OF_SCOPE,
                    in_scope=False,
                    min_confidence=0.0,
                    auto_apply_threshold=0.0,
                    description=CATEGORY_DESCRIPTION[RepairCategory.OUT_OF_SCOPE],
                    out_of_scope_reason=reason,
                )

        # Check in-scope patterns
        for category, patterns in _PATTERNS.items():
            for pattern in patterns:
                if pattern.search(combined):
                    return ScopeDecision(
                        category=category,
                        in_scope=True,
                        min_confidence=MIN_CONFIDENCE[category],
                        auto_apply_threshold=AUTO_APPLY_THRESHOLD[category],
                        description=CATEGORY_DESCRIPTION[category],
                    )

        # No match → out of scope
        return ScopeDecision(
            category=RepairCategory.OUT_OF_SCOPE,
            in_scope=False,
            min_confidence=0.0,
            auto_apply_threshold=0.0,
            description=CATEGORY_DESCRIPTION[RepairCategory.OUT_OF_SCOPE],
            out_of_scope_reason="No matching pattern in v1 scope",
        )

    def is_auto_appliable(
        self,
        category: RepairCategory,
        confidence: float,
        source_layer: str,
    ) -> bool:
        """Quick check: can this fix be auto-applied?"""
        threshold = AUTO_APPLY_THRESHOLD.get(category, 0.0)
        if threshold == 0.0:
            return False
        if source_layer in ("local_llm", "anthropic_llm"):
            return False  # LLM never auto-applies
        return confidence >= threshold

    def scope_summary(self) -> dict:
        """Return a summary of the current scope for API/docs."""
        return {
            "version": "v1",
            "language": "Python only",
            "in_scope_categories": [
                {
                    "name": cat.value,
                    "description": CATEGORY_DESCRIPTION[cat],
                    "min_confidence": MIN_CONFIDENCE[cat],
                    "auto_apply_threshold": AUTO_APPLY_THRESHOLD[cat],
                    "auto_apply_enabled": AUTO_APPLY_THRESHOLD[cat] > 0,
                }
                for cat in RepairCategory
                if cat != RepairCategory.OUT_OF_SCOPE
            ],
            "out_of_scope": [
                "Semantic logic errors",
                "Architecture/refactoring",
                "Database migrations",
                "Auth/security code",
                "Multi-file semantic changes",
                "TypeScript/JavaScript (v2)",
            ],
            "philosophy": "boring, narrow, trusted > clever, broad, risky",
        }
