"""
AutoFix AI v5.0 — LLM Service
Routes repair requests to local model (llama.cpp) or Anthropic API.
Local first. Anthropic only if API key set and local fails/times out.
Attempt-aware prompting: failed patches injected into context.
"""
from __future__ import annotations
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from app.core.config import settings
from app.services.fingerprinting import ParsedError

log = structlog.get_logger(__name__)

SYSTEM_PROMPT = """You are AutoFix AI — an autonomous Python repair engine.

Your job: analyze a Python error and generate a MINIMAL, CORRECT patch.

OUTPUT FORMAT: Respond with ONLY valid JSON:
{
  "patch": "unified diff or code replacement — minimal change only",
  "explanation": "one sentence: what was wrong and what was fixed",
  "confidence": 0.85,
  "root_cause": "specific technical root cause",
  "fix_type": "one of: add_import|fix_typo|add_package|fix_logic|fix_syntax|fix_config|fix_async|fix_type"
}

RULES:
- patch must be a minimal unified diff (--- a/file +++ b/file @@ ... context)
- if you cannot generate a valid patch, return confidence < 0.3
- never generate patches that: make network calls, read files outside the repo, import os/subprocess with shell=True
- confidence 1.0 = 100% certain; 0.0 = no idea
- DO NOT wrap output in markdown code blocks
"""


@dataclass
class LLMResponse:
    patch: str
    explanation: str
    confidence: float
    root_cause: str
    fix_type: str
    model_used: str
    cost_usd: float
    input_tokens: int
    output_tokens: int
    elapsed_ms: int


class LLMService:
    """
    Routes to:
    1. Local llama.cpp server (default, $0)
    2. Anthropic API (fallback if key set and local unavailable)
    """

    def __init__(self):
        self._local_client = httpx.AsyncClient(
            base_url=settings.LOCAL_MODEL_URL,
            timeout=settings.LOCAL_MODEL_TIMEOUT,
        )
        self._anthropic_client: httpx.AsyncClient | None = None
        if settings.has_anthropic:
            self._anthropic_client = httpx.AsyncClient(
                base_url="https://api.anthropic.com",
                headers={
                    "x-api-key": settings.ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                timeout=120,
            )

    async def generate_patch(
        self,
        parsed: ParsedError,
        traceback: str,
        repo_context: str = "",
        wiki_context: list[dict] = None,
        attempt_history: list[dict] = None,
        iteration: int = 1,
    ) -> LLMResponse:
        """Generate a repair patch. Tries local first, Anthropic as fallback."""
        user_message = self._build_user_message(
            parsed, traceback, repo_context, wiki_context or [], attempt_history or [], iteration
        )

        # Try local model first
        if settings.has_local_llm and (settings.LLM_PREFER_LOCAL or not settings.has_anthropic):
            try:
                return await self._call_local(user_message)
            except Exception as e:
                log.warning("local_llm_failed", error=str(e), iteration=iteration)
                if not settings.has_anthropic:
                    raise

        # Anthropic fallback
        if settings.has_anthropic:
            return await self._call_anthropic(user_message)

        raise RuntimeError("No LLM backend available")

    def _build_user_message(
        self,
        parsed: ParsedError,
        traceback: str,
        repo_context: str,
        wiki_context: list[dict],
        attempt_history: list[dict],
        iteration: int,
    ) -> str:
        parts = [
            "## Error Information",
            f"**Type:** {parsed.error_type}",
            f"**Category:** {parsed.error_category}",
            f"**Message:** {parsed.error_value}",
            f"**Package:** {parsed.package or 'unknown'}",
            "",
            "## Full Traceback",
            "```",
            traceback[:3000],  # truncate long tracebacks
            "```",
        ]

        if wiki_context:
            parts += ["", "## Relevant Knowledge (from wiki)"]
            for page in wiki_context[:3]:
                parts += [f"### {page.get('title', 'Unknown')}", page.get("content", "")[:500]]

        if repo_context:
            parts += ["", "## Repository Context", "```python", repo_context[:4000], "```"]

        if attempt_history and iteration > 1:
            parts += ["", "## Previous Failed Attempts (DO NOT repeat these)"]
            for attempt in attempt_history[-3:]:  # last 3 only
                parts += [
                    f"**Attempt {attempt['iteration']} failed:** {attempt.get('failure', 'unknown reason')}",
                    "```diff",
                    attempt["patch"][:500],
                    "```",
                ]

        parts += ["", "## Task", "Generate a minimal, correct patch for this error. Output JSON only."]
        return "\n".join(parts)

    async def _call_local(self, user_message: str) -> LLMResponse:
        """Call local llama.cpp server (OpenAI-compatible API)."""
        start_ms = time.perf_counter() * 1000

        payload = {
            "model": settings.LOCAL_MODEL_NAME,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            "max_tokens": settings.LOCAL_MODEL_MAX_TOKENS,
            "temperature": settings.LOCAL_MODEL_TEMPERATURE,
            "response_format": {"type": "json_object"},
            "stream": False,
        }

        resp = await self._local_client.post("/chat/completions", json=payload)
        resp.raise_for_status()
        data = resp.json()

        content = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        elapsed = int(time.perf_counter() * 1000 - start_ms)

        return self._parse_response(content, settings.LOCAL_MODEL_NAME, 0.0,
                                    usage.get("prompt_tokens", 0),
                                    usage.get("completion_tokens", 0), elapsed)

    async def _call_anthropic(self, user_message: str) -> LLMResponse:
        """Call Anthropic API."""
        start_ms = time.perf_counter() * 1000

        payload = {
            "model": settings.ANTHROPIC_MODEL,
            "max_tokens": 2048,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_message}],
        }

        resp = await self._anthropic_client.post("/v1/messages", json=payload)
        resp.raise_for_status()
        data = resp.json()

        content = data["content"][0]["text"]
        usage = data.get("usage", {})
        elapsed = int(time.perf_counter() * 1000 - start_ms)

        # Anthropic pricing (Claude Sonnet): $3/MTok input, $15/MTok output
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        cost = (input_tokens / 1_000_000 * 3.0) + (output_tokens / 1_000_000 * 15.0)

        return self._parse_response(content, settings.ANTHROPIC_MODEL, cost,
                                    input_tokens, output_tokens, elapsed)

    def _parse_response(
        self,
        content: str,
        model: str,
        cost: float,
        input_tokens: int,
        output_tokens: int,
        elapsed_ms: int,
    ) -> LLMResponse:
        """Parse JSON response from model."""
        # Strip markdown fences if model included them
        content = content.strip()
        if content.startswith("```"):
            content = content.split("\n", 1)[1].rsplit("```", 1)[0]

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            # Try to extract JSON block
            import re
            m = re.search(r"\{[^}]+\}", content, re.DOTALL)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                except json.JSONDecodeError:
                    parsed = {}
            else:
                parsed = {}

        return LLMResponse(
            patch=parsed.get("patch", ""),
            explanation=parsed.get("explanation", "No explanation provided"),
            confidence=float(parsed.get("confidence", 0.5)),
            root_cause=parsed.get("root_cause", ""),
            fix_type=parsed.get("fix_type", "fix_logic"),
            model_used=model,
            cost_usd=cost,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            elapsed_ms=elapsed_ms,
        )

    async def close(self) -> None:
        await self._local_client.aclose()
        if self._anthropic_client:
            await self._anthropic_client.aclose()
