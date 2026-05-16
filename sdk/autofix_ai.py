"""
AutoFix AI v5.0 — Python SDK
pip install autofix-ai

Usage:
    from autofix_ai import AutoFixClient, autofix

    # Simple one-liner (catches exceptions automatically)
    @autofix
    def my_function():
        import sqlalchemy  # if missing, AutoFix patches requirements.txt

    # Or use the client directly
    client = AutoFixClient(api_key="af_xxx")
    result = client.repair(traceback_text)
    print(result.patch)
    print(f"Fixed by: {result.source_layer} in {result.elapsed_ms}ms, cost ${result.cost_usd:.4f}")
"""
from __future__ import annotations
import sys
import traceback as tb_module
import functools
import os
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

F = TypeVar("F", bound=Callable)


@dataclass
class RepairResult:
    session_id: str
    status: str             # fixed | failed | loop_detected
    source_layer: str       # rule | l1_cache | vector_cache | local_llm | anthropic_llm
    patch: str | None
    confidence: float
    elapsed_ms: int
    cost_usd: float
    explanation: str
    events: list[dict]

    @property
    def fixed(self) -> bool:
        return self.status == "fixed"

    @property
    def free(self) -> bool:
        """True if fix cost $0 (rule engine / cache hit)."""
        return self.cost_usd == 0.0


class AutoFixClient:
    """
    AutoFix AI Python client.

    Args:
        api_key: Your AutoFix AI API key (or set AUTOFIX_API_KEY env var)
        api_url: API endpoint (default: https://api.autofix.ai)
        timeout: Request timeout in seconds (default: 120)
    """

    def __init__(
        self,
        api_key: str | None = None,
        api_url: str = "https://api.autofix.ai",
        timeout: int = 120,
    ):
        self.api_key = api_key or os.environ.get("AUTOFIX_API_KEY", "")
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout

        if not self.api_key:
            raise ValueError(
                "AutoFix AI API key required. Set AUTOFIX_API_KEY env var "
                "or pass api_key= to AutoFixClient().\n"
                "Get a free key at https://app.autofix.ai/api-keys"
            )

    def repair(
        self,
        traceback_text: str,
        repo_path: str | None = None,
        validation_level: str = "basic",
    ) -> RepairResult:
        """
        Synchronous repair. Blocks until fix is found or all tiers exhausted.

        Args:
            traceback_text: Full Python traceback string
            repo_path:      Absolute path to repo (enables code-aware fixes)
            validation_level: basic | imports | tests

        Returns:
            RepairResult with patch, explanation, cost, and source layer
        """
        import asyncio
        return asyncio.run(self.arepair(traceback_text, repo_path, validation_level))

    async def arepair(
        self,
        traceback_text: str,
        repo_path: str | None = None,
        validation_level: str = "basic",
    ) -> RepairResult:
        """Async repair. Use in async contexts."""
        import httpx
        import json

        events: list[dict] = []
        final_event: dict | None = None

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            async with client.stream(
                "POST",
                f"{self.api_url}/api/v1/repairs",
                headers={
                    "X-API-Key": self.api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "traceback": traceback_text,
                    "repo_path": repo_path,
                    "validation_level": validation_level,
                },
            ) as resp:
                resp.raise_for_status()
                buf = ""
                async for chunk in resp.aiter_text():
                    buf += chunk
                    parts = buf.split("\n\n")
                    buf = parts.pop()
                    for part in parts:
                        data_line = next(
                            (l for l in part.split("\n") if l.startswith("data:")),
                            None
                        )
                        if data_line:
                            try:
                                evt = json.loads(data_line[5:])
                                events.append(evt)
                                if evt.get("event") == "REPAIR_COMPLETE":
                                    final_event = evt
                            except json.JSONDecodeError:
                                pass

        if not final_event:
            return RepairResult(
                session_id="unknown", status="failed", source_layer="unknown",
                patch=None, confidence=0.0, elapsed_ms=0, cost_usd=0.0,
                explanation="No response received", events=events
            )

        return RepairResult(
            session_id=final_event.get("session_id", ""),
            status=final_event.get("status", "failed"),
            source_layer=final_event.get("source_layer", "unknown"),
            patch=final_event.get("patch"),
            confidence=float(final_event.get("confidence", 0.0)),
            elapsed_ms=int(final_event.get("total_elapsed_ms", 0)),
            cost_usd=float(final_event.get("llm_cost_usd", 0.0)),
            explanation=final_event.get("explanation", ""),
            events=events,
        )

    def repair_exception(
        self,
        exc: BaseException,
        repo_path: str | None = None,
    ) -> RepairResult:
        """Repair from a live exception object."""
        tb_text = "".join(tb_module.format_exception(type(exc), exc, exc.__traceback__))
        return self.repair(tb_text, repo_path=repo_path)


# ── Decorator ─────────────────────────────────────────────────────────────────
def autofix(
    func: F | None = None,
    *,
    api_key: str | None = None,
    api_url: str = "https://api.autofix.ai",
    auto_print: bool = True,
    reraise: bool = True,
) -> F | Callable[[F], F]:
    """
    Decorator that catches exceptions and attempts AutoFix repair.

    Usage:
        @autofix
        def risky_function():
            import missing_package

        @autofix(auto_print=True, reraise=False)
        def another_function():
            ...
    """
    def decorator(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                tb_text = "".join(
                    tb_module.format_exception(type(exc), exc, exc.__traceback__)
                )

                if auto_print:
                    print(f"\n🔍 AutoFix AI: Caught {type(exc).__name__}", file=sys.stderr)
                    print(f"   {exc}", file=sys.stderr)

                try:
                    client = AutoFixClient(api_key=api_key, api_url=api_url)
                    result = client.repair(tb_text)

                    if auto_print:
                        if result.fixed:
                            print(f"✅ Fixed via {result.source_layer} in {result.elapsed_ms}ms "
                                  f"(${result.cost_usd:.4f})", file=sys.stderr)
                            if result.patch:
                                print(f"\n📋 Patch:\n{result.patch[:500]}", file=sys.stderr)
                        else:
                            print(f"❌ AutoFix could not find a fix automatically.", file=sys.stderr)

                except Exception as autofix_err:
                    if auto_print:
                        print(f"⚠️  AutoFix API error: {autofix_err}", file=sys.stderr)

                if reraise:
                    raise
                return None

        return wrapper  # type: ignore

    if func is not None:
        return decorator(func)
    return decorator


# ── CLI ───────────────────────────────────────────────────────────────────────
def main() -> None:
    """autofix-ai CLI — pipe a traceback and get a fix."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="autofix",
        description="AutoFix AI — Autonomous Python error repair",
    )
    parser.add_argument(
        "traceback_file",
        nargs="?",
        help="File containing Python traceback (default: stdin)",
    )
    parser.add_argument("--api-key", default=os.environ.get("AUTOFIX_API_KEY", ""))
    parser.add_argument("--api-url", default="https://api.autofix.ai")
    parser.add_argument("--repo", help="Repo path for code-aware fixes")
    parser.add_argument("--validation", choices=["basic", "imports", "tests"], default="basic")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args()

    if args.traceback_file:
        with open(args.traceback_file) as f:
            tb_text = f.read()
    else:
        print("Paste traceback (Ctrl+D when done):", file=sys.stderr)
        tb_text = sys.stdin.read()

    if not tb_text.strip():
        parser.error("Empty traceback")

    client = AutoFixClient(api_key=args.api_key, api_url=args.api_url)
    result = client.repair(tb_text, repo_path=args.repo, validation_level=args.validation)

    if args.json:
        import json
        print(json.dumps({
            "status": result.status,
            "source_layer": result.source_layer,
            "confidence": result.confidence,
            "elapsed_ms": result.elapsed_ms,
            "cost_usd": result.cost_usd,
            "patch": result.patch,
            "explanation": result.explanation,
        }, indent=2))
    else:
        status_icon = "✅" if result.fixed else "❌"
        print(f"\n{status_icon} Status:       {result.status}")
        print(f"   Layer:        {result.source_layer}")
        print(f"   Confidence:   {result.confidence:.1%}")
        print(f"   Elapsed:      {result.elapsed_ms}ms")
        print(f"   LLM Cost:     ${result.cost_usd:.4f}")
        print(f"   Explanation:  {result.explanation}")
        if result.patch:
            print(f"\n📋 Patch:\n{result.patch[:1000]}")


if __name__ == "__main__":
    main()
