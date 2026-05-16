"""
AutoFix AI v5.0 — GitHub PR Commenter
The product lives here: a PR comment with a patch suggestion.

If AutoFix cannot comment on a PR and propose a patch, it is not a product yet.

Comment format is designed for developer trust:
  1. One-line headline (what was fixed, confidence, cost)
  2. What broke (plain English root cause, not exception name)
  3. Suggested patch (syntax-highlighted diff or bash command)
  4. What AutoFix refused to touch (explicit safety boundary)
  5. Feedback buttons (👍 Accept / 👎 Reject / 🔄 Revert)

Design principles:
  - Terse by default. Developers in CI are already irritated.
  - Never claim certainty. Use "suggests" not "fixed".
  - Show the patch. Don't describe it. Show it.
  - One comment per PR (update existing, don't spam).
  - Include an audit trail link. Enterprise needs it.
"""
from __future__ import annotations
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import structlog

log = structlog.get_logger(__name__)

# Comment header for idempotent updates (find-and-replace existing comment)
COMMENT_MARKER = "<!-- autofix-ai-comment -->"
COMMENT_VERSION = "v5"


@dataclass
class PRComment:
    """Structured PR comment ready for GitHub API."""
    body: str
    session_id: str
    confidence: float
    apply_mode: str
    cost_usd: float
    is_update: bool = False     # updating existing comment
    existing_comment_id: Optional[int] = None


@dataclass
class RepairSummary:
    """Everything needed to generate a PR comment."""
    session_id: str
    error_type: str
    error_value: str
    error_category: str
    root_cause: str         # plain English
    patch: str
    confidence: float
    source_layer: str
    apply_mode: str         # safe_auto_apply | llm_review | suggest_only
    cost_usd: float
    elapsed_ms: int
    rule_id: Optional[str] = None
    refused_changes: list[str] = field(default_factory=list)
    validation_checks: dict = field(default_factory=dict)
    was_auto_applied: bool = False


class PRCommenter:
    """
    Generates GitHub PR comments for CI repair suggestions.
    Handles finding, creating, and updating comments.
    """

    def __init__(self, github_token: str, repo: str):
        self._token = github_token
        self._repo = repo     # "owner/repo"

    # ── Comment generation ────────────────────────────────────────────────────
    def build_comment(self, repair: RepairSummary) -> str:
        """
        Build the full PR comment body.
        Designed to be scannable in 30 seconds by an irritated developer.
        """
        # Status line
        status_icon = {
            "safe_auto_apply": "🟢",
            "llm_review":      "🟡",
            "suggest_only":    "⚪",
        }.get(repair.apply_mode, "⚪")

        layer_label = {
            "rule":          "rule engine",
            "l1_cache":      "cache hit",
            "vector_cache":  "memory",
            "local_llm":     "local LLM",
            "anthropic_llm": "Claude",
        }.get(repair.source_layer, repair.source_layer)

        cost_str = f"${repair.cost_usd:.4f}" if repair.cost_usd > 0 else "$0.00"
        applied_str = " **→ Applied automatically**" if repair.was_auto_applied else ""

        action_str = {
            "safe_auto_apply": f"**Auto-applied**{applied_str}",
            "llm_review":      "**Suggested** (review required before applying)",
            "suggest_only":    "**Suggested** (apply manually if correct)",
        }.get(repair.apply_mode, "**Suggested**")

        # Patch block
        patch_section = self._format_patch(repair.patch, repair.error_category)

        # Validation checks
        checks_section = ""
        if repair.validation_checks:
            check_rows = "\n".join(
                f"| `{check}` | {'✅' if ok else '❌'} |"
                for check, ok in repair.validation_checks.items()
            )
            checks_section = f"\n**Validation:**\n| Check | Result |\n|-------|--------|\n{check_rows}\n"

        # Refused changes
        refused_section = ""
        if repair.refused_changes:
            refused_items = "\n".join(f"- {r}" for r in repair.refused_changes)
            refused_section = f"\n**AutoFix did not touch:**\n{refused_items}\n"

        # Feedback links (only for non-auto-applied)
        feedback_section = ""
        if not repair.was_auto_applied:
            feedback_section = (
                f"\n---\n"
                f"Was this helpful? "
                f"[👍 Mark accepted]({self._feedback_url(repair.session_id, 'accepted')}) · "
                f"[👎 Mark rejected]({self._feedback_url(repair.session_id, 'rejected')}) · "
                f"[📋 Audit log]({self._audit_url(repair.session_id)})"
            )

        return f"""{COMMENT_MARKER}
## {status_icon} AutoFix AI — {self._headline(repair)}

{action_str} · **{repair.confidence:.0%} confidence** · via {layer_label} · {cost_str}

### What broke
{repair.root_cause}

### Suggested fix
{patch_section}
{checks_section}{refused_section}
<details>
<summary>Debug info</summary>

- **Session:** `{repair.session_id[:16]}`
- **Error:** `{repair.error_type}: {repair.error_value[:100]}`
- **Rule:** `{repair.rule_id or 'N/A'}`
- **Elapsed:** {repair.elapsed_ms}ms

</details>
{feedback_section}
---
*[AutoFix AI](https://autofix.ai) · [Docs](https://docs.autofix.ai) · [Settings]({self._settings_url()})*"""

    def _headline(self, repair: RepairSummary) -> str:
        """One-line headline for notification preview."""
        desc = {
            "dependency":   f"Install `{self._extract_package(repair.error_value)}`",
            "env_var":      f"Guard `{self._extract_env_var(repair.error_value)}` env var",
            "lint":         "Fix lint violation",
            "config_drift": "Fix dependency version conflict",
            "obvious_test": "Fix test collection error",
        }.get(repair.error_category, f"Fix `{repair.error_type}`")
        return desc

    def _format_patch(self, patch: str, category: str) -> str:
        """Format the patch for display in a GitHub comment."""
        if not patch or not patch.strip():
            return "*No patch generated.*"

        # Detect format
        if patch.strip().startswith("---") or patch.strip().startswith("+++"):
            lang = "diff"
        elif patch.strip().startswith("#") or "pip install" in patch.lower():
            lang = "bash"
        else:
            lang = "python"

        preview = patch[:1500]
        if len(patch) > 1500:
            preview += "\n# [...truncated, see full patch in audit log]"

        return f"```{lang}\n{preview}\n```"

    def _feedback_url(self, session_id: str, outcome: str) -> str:
        return f"https://app.autofix.ai/feedback/{session_id}?outcome={outcome}"

    def _audit_url(self, session_id: str) -> str:
        return f"https://app.autofix.ai/sessions/{session_id}"

    def _settings_url(self) -> str:
        return "https://app.autofix.ai/settings"

    @staticmethod
    def _extract_package(error_value: str) -> str:
        m = re.search(r"No module named '([^']+)'", error_value)
        return m.group(1) if m else "missing-package"

    @staticmethod
    def _extract_env_var(error_value: str) -> str:
        m = re.search(r"'([A-Z][A-Z_0-9]+)'", error_value)
        return m.group(1) if m else "ENV_VAR"

    # ── GitHub API calls ──────────────────────────────────────────────────────
    async def post_or_update_comment(
        self,
        pr_number: int,
        repair: RepairSummary,
    ) -> dict:
        """
        Post a new PR comment or update the existing AutoFix comment.
        Idempotent: finds existing comment via COMMENT_MARKER and updates it.
        """
        try:
            import httpx

            body = self.build_comment(repair)
            headers = {
                "Authorization": f"token {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            base = f"https://api.github.com/repos/{self._repo}"

            async with httpx.AsyncClient(timeout=15) as client:
                # Find existing AutoFix comment
                existing_id = await self._find_existing_comment(client, headers, base, pr_number)

                if existing_id:
                    # Update existing comment
                    resp = await client.patch(
                        f"{base}/issues/comments/{existing_id}",
                        headers=headers,
                        json={"body": body},
                    )
                    log.info("pr_comment_updated",
                             pr=pr_number, comment_id=existing_id,
                             session=repair.session_id[:12])
                else:
                    # Create new comment
                    resp = await client.post(
                        f"{base}/issues/{pr_number}/comments",
                        headers=headers,
                        json={"body": body},
                    )
                    log.info("pr_comment_created",
                             pr=pr_number, session=repair.session_id[:12])

                if resp.status_code in (200, 201):
                    return {
                        "status": "ok",
                        "comment_id": resp.json().get("id"),
                        "updated": existing_id is not None,
                        "url": resp.json().get("html_url"),
                    }
                else:
                    log.error("pr_comment_failed",
                              status=resp.status_code, body=resp.text[:200])
                    return {"status": "error", "http_status": resp.status_code}

        except Exception as e:
            log.error("pr_comment_exception", error=str(e))
            return {"status": "error", "error": str(e)}

    async def _find_existing_comment(
        self, client, headers: dict, base: str, pr_number: int
    ) -> Optional[int]:
        """Find an existing AutoFix comment on this PR."""
        try:
            resp = await client.get(
                f"{base}/issues/{pr_number}/comments",
                headers=headers,
                params={"per_page": 100},
            )
            if resp.status_code != 200:
                return None
            for comment in resp.json():
                if COMMENT_MARKER in comment.get("body", ""):
                    return comment["id"]
        except Exception:
            pass
        return None

    async def post_out_of_scope_comment(
        self,
        pr_number: int,
        error_type: str,
        reason: str,
        session_id: str,
    ) -> None:
        """
        Post a brief 'out of scope' comment so developers know AutoFix saw the failure.
        Keeps it terse — just a status line, not a full comment.
        """
        try:
            import httpx
            body = (
                f"{COMMENT_MARKER}\n"
                f"⚪ **AutoFix AI** — `{error_type}` is outside v1 repair scope "
                f"({reason}). No fix attempted. "
                f"[Why?](https://docs.autofix.ai/scope)"
            )
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    f"https://api.github.com/repos/{self._repo}/issues/{pr_number}/comments",
                    headers={
                        "Authorization": f"token {self._token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json={"body": body},
                )
        except Exception as e:
            log.warning("out_of_scope_comment_failed", error=str(e))
