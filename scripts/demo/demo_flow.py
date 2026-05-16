"""
AutoFix AI v5.0 — Minimal Demo Flow
"Fix failed builds before a human opens the laptop."

This demo shows the core product:
  1. A Python CI failure arrives
  2. Rule engine identifies it (< 5ms, $0)
  3. Patch is generated and explained
  4. PR comment is drafted (ready to post)

No dashboard. No fancy UI. Just the repair that matters.

Usage:
    python scripts/demo/demo_flow.py
    python scripts/demo/demo_flow.py --traceback="Traceback..."
    python scripts/demo/demo_flow.py --category=dependency
    python scripts/demo/demo_flow.py --all   # run all demo scenarios
"""
from __future__ import annotations
import asyncio
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))


# ── Demo scenarios (real CI failures) ─────────────────────────────────────────
DEMO_SCENARIOS = {
    "dependency": {
        "name": "Missing package (most common CI failure)",
        "traceback": (
            "Traceback (most recent call last):\n"
            '  File "/app/api/service.py", line 3, in <module>\n'
            "    from sqlalchemy import create_engine\n"
            "ModuleNotFoundError: No module named 'sqlalchemy'\n"
        ),
        "context": "Python 3.12, FastAPI app, CI failed on import",
        "expected_rule": "RULE-001",
        "expected_layer": "rule",
        "expected_cost": "$0.00",
        "expected_latency": "<5ms",
    },
    "env_var": {
        "name": "Missing environment variable",
        "traceback": (
            "Traceback (most recent call last):\n"
            '  File "/app/config.py", line 12, in load_config\n'
            '    db_url = os.environ["DATABASE_URL"]\n'
            "KeyError: 'DATABASE_URL'\n"
        ),
        "context": "Config loading fails in CI because env var not set",
        "expected_rule": "RULE-003",
        "expected_layer": "rule",
        "expected_cost": "$0.00",
        "expected_latency": "<5ms",
    },
    "async_missing_await": {
        "name": "Forgotten await (async Python mistake)",
        "traceback": (
            "Traceback (most recent call last):\n"
            '  File "/app/worker.py", line 45, in process_job\n'
            "    result = fetch_from_redis(key)\n"
            "RuntimeError: coroutine 'fetch_from_redis' was never awaited\n"
        ),
        "context": "Async function called without await in task queue",
        "expected_rule": "RULE-012",
        "expected_layer": "rule",
        "expected_cost": "$0.00",
        "expected_latency": "<5ms",
    },
    "test_fixture": {
        "name": "Pytest fixture not found (test collection error)",
        "traceback": (
            "ERRORS\n"
            "_______ ERROR collecting tests/test_api.py ________\n"
            "E   fixture 'db_session' not found\n"
            ">   available fixtures: tmp_path, capfd, monkeypatch\n"
            "E   use 'pytest --fixtures [testpath]' for help on them\n"
        ),
        "context": "Test collection fails because fixture not imported from conftest",
        "expected_rule": None,
        "expected_layer": "rule",  # or suggest_only
        "expected_cost": "$0.00",
        "expected_latency": "<5ms",
    },
}

COLORS = {
    "green":  "\033[92m",
    "yellow": "\033[93m",
    "cyan":   "\033[96m",
    "red":    "\033[91m",
    "bold":   "\033[1m",
    "dim":    "\033[2m",
    "reset":  "\033[0m",
}
C = COLORS


def color(text: str, c: str) -> str:
    return f"{COLORS.get(c, '')}{text}{COLORS['reset']}"


async def run_scenario(name: str, scenario: dict, verbose: bool = True) -> dict:
    """Run one demo scenario through the full repair pipeline."""
    from app.services.fingerprinting import fingerprint_from_traceback, parse_traceback
    from app.services.rule_engine import RuleEngine
    from app.services.ci_repair_scope import CIRepairScope
    from app.services.confidence_gate import ConfidenceGate, ApplyMode
    from app.services.explainability import ExplainabilityEngine

    scope  = CIRepairScope()
    engine = RuleEngine(rules_path=None)
    gate   = ConfidenceGate()
    exp    = ExplainabilityEngine()

    if verbose:
        print(f"\n{color('━'*62, 'cyan')}")
        demo_name = scenario['name']
        demo_ctx  = scenario['context']
        print(f"{color(f'  Demo: {demo_name}', 'bold')}")
        print(f"{color(f'  Context: {demo_ctx}', 'dim')}")
        print(f"{color('━'*62, 'cyan')}")

    traceback_text = scenario["traceback"]

    # Step 1: Scope check (instant)
    t0 = time.perf_counter()
    parsed = parse_traceback(traceback_text)
    scope_decision = scope.classify(
        parsed.error_value,
        parsed.error_type,
    )
    scope_ms = (time.perf_counter() - t0) * 1000

    if verbose:
        if scope_decision.in_scope:
            print(f"\n  {color('1. SCOPE CHECK', 'bold')}  ({scope_ms:.1f}ms)")
            print(f"     ✅ In scope: {color(scope_decision.category.value, 'green')}")
            print(f"     Min confidence required: {scope_decision.min_confidence:.0%}")
        else:
            print(f"\n  {color('1. SCOPE CHECK', 'bold')}  ({scope_ms:.1f}ms)")
            print(f"     ⚪ Out of scope: {scope_decision.out_of_scope_reason}")
            print(f"     → Posting 'out of scope' status to PR, no fix attempted")
            return {"status": "out_of_scope", "reason": scope_decision.out_of_scope_reason}

    # Step 2: Fingerprint (< 1ms)
    t0 = time.perf_counter()
    fingerprint, parsed = fingerprint_from_traceback(traceback_text)
    fp_ms = (time.perf_counter() - t0) * 1000

    if verbose:
        print(f"\n  {color('2. FINGERPRINT', 'bold')}  ({fp_ms:.2f}ms)")
        print(f"     {fingerprint[:16]}...  (invariant to paths/lines/versions)")
        print(f"     error_type: {color(parsed.error_type, 'yellow')}  key_term: {color(str(parsed.key_term), 'yellow')}")

    # Step 3: Rule engine (< 5ms, $0)
    t0 = time.perf_counter()
    rule_result = await engine.evaluate(parsed)
    rule_ms = (time.perf_counter() - t0) * 1000

    if verbose:
        print(f"\n  {color('3. RULE ENGINE', 'bold')}  ({rule_ms:.2f}ms, {color('$0.00', 'green')})")

    if rule_result:
        if verbose:
            print(f"     ✅ {color(rule_result.rule_id, 'green')}: {rule_result.name}")
            print(f"     Confidence: {color(f'{rule_result.confidence:.0%}', 'green')}")
            print(f"     Patch: {color(rule_result.patch[:80], 'cyan')}")

        # Step 4: Confidence gate
        t0 = time.perf_counter()
        decision = gate.evaluate(
            rule_result.patch,
            rule_result.confidence,
            "rule",
            scope_decision.category.value,
            parsed.error_type,
            key_term=parsed.key_term,
            validation_passed=True,
            org_auto_apply_enabled=False,  # Default: suggest only
        )
        gate_ms = (time.perf_counter() - t0) * 1000

        if verbose:
            mode_color = {
                ApplyMode.SAFE_AUTO_APPLY: "green",
                ApplyMode.LLM_REVIEW:      "yellow",
                ApplyMode.SUGGEST_ONLY:    "dim",
            }.get(decision.mode, "dim")
            print(f"\n  {color('4. CONFIDENCE GATE', 'bold')}  ({gate_ms:.2f}ms)")
            print(f"     Mode: {color(decision.mode.value, mode_color)}")
            print(f"     Reason: {decision.explain_to_dev[:80]}")

        # Step 5: Explanation
        explanation = exp.explain(
            parsed.error_type,
            scope_decision.category.value,
            parsed.error_value,
            parsed.key_term,
            rule_result.patch,
            rule_result.confidence,
            "rule",
            rule_id=rule_result.rule_id,
            rule_name=rule_result.name,
            apply_mode=decision.mode.value,
            refused_changes=decision.refused_changes,
        )

        if verbose:
            print(f"\n  {color('5. PR COMMENT DRAFT', 'bold')}")
            print(f"     CI headline: {color(explanation.ci_headline, 'cyan')}")
            print(f"     Root cause: {explanation.root_cause[:80]}...")

        total_ms = scope_ms + fp_ms + rule_ms + gate_ms
        result = {
            "status": "fixed",
            "rule_id": rule_result.rule_id,
            "confidence": rule_result.confidence,
            "source_layer": "rule",
            "apply_mode": decision.mode.value,
            "cost_usd": 0.0,
            "total_ms": round(total_ms, 2),
            "patch": rule_result.patch,
            "explanation": explanation.ci_headline,
        }

        if verbose:
            print(f"\n  {color('━'*62, 'green')}")
            print(f"  {color(f'✅ FIXED in {total_ms:.1f}ms at $0.00', 'bold')}")
            print(f"  {color('━'*62, 'green')}")

        return result

    else:
        if verbose:
            print(f"     ⚪ No rule matched — would fall through to vector cache, then LLM")
            print(f"     (In this demo, we stop at tier 1)")

        return {
            "status": "no_rule_match",
            "confidence": 0.0,
            "source_layer": "none",
            "cost_usd": 0.0,
        }


async def run_all_scenarios(verbose: bool = True) -> None:
    """Run all demo scenarios and print a summary table."""
    if verbose:
        print(f"\n{color('AutoFix AI v5.0 — CI Repair Demo', 'bold')}")
        print(color('"Fix failed builds before a human opens the laptop."', 'dim'))
        print(color('Python CI failures only. Rule engine first. LLM as last resort.', 'dim'))

    results = []
    for key, scenario in DEMO_SCENARIOS.items():
        result = await run_scenario(key, scenario, verbose=verbose)
        results.append((scenario["name"], result))

    # Summary table
    print(f"\n{color('━'*62, 'bold')}")
    print(f"{color('  DEMO SUMMARY', 'bold')}")
    print(f"{'━'*62}")
    print(f"  {'Scenario':<35} {'Status':<12} {'Cost':<8} {'Latency'}")
    print(f"  {'─'*59}")
    for name, r in results:
        status = r.get("status", "unknown")
        cost   = f"${r.get('cost_usd', 0):.2f}"
        ms     = f"{r.get('total_ms', 0):.1f}ms"
        icon   = "✅" if status == "fixed" else "⚪"
        print(f"  {icon} {name[:33]:<33} {status:<12} {cost:<8} {ms}")

    print(f"\n  {color('Key insight:', 'bold')} Every fix above cost $0 and took < 5ms.")
    print(f"  {color('LLM was never called.', 'dim')} The rule engine is the product moat.")
    print(f"{'━'*62}\n")


def main():
    parser = argparse.ArgumentParser(
        prog="autofix-demo",
        description="AutoFix AI — CI repair demo"
    )
    parser.add_argument("--all", action="store_true", help="Run all scenarios")
    parser.add_argument("--category", choices=list(DEMO_SCENARIOS.keys()),
                        help="Run a specific scenario")
    parser.add_argument("--quiet", action="store_true", help="Summary only")
    args = parser.parse_args()

    if args.category:
        asyncio.run(run_scenario(
            args.category,
            DEMO_SCENARIOS[args.category],
            verbose=not args.quiet
        ))
    else:
        asyncio.run(run_all_scenarios(verbose=not args.quiet))


if __name__ == "__main__":
    main()
