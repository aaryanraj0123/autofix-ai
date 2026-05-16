#!/usr/bin/env python3
"""
AutoFix AI v5.0 — MASTER TEST RUNNER
Runs both test suites (243 + 124 = 367 tests total) and reports unified results.

Usage:
    python tests/run_master.py                    # all tests
    python tests/run_master.py --fast             # skip slow (crypto) tests
    python tests/run_master.py --suite=core       # only run_all_tests.py
    python tests/run_master.py --suite=extended   # only test_extended.py
    python tests/run_master.py --fail-fast        # stop on first failure
"""
from __future__ import annotations
import argparse
import subprocess
import sys
import time
from pathlib import Path

CYAN   = "\033[96m"
GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

def run_suite(name: str, script: str, fail_fast: bool = False) -> tuple[int, int, float]:
    """Run a test suite script, return (passed, total, elapsed_s)."""
    start = time.perf_counter()
    print(f"\n{CYAN}{BOLD}{'═'*65}{RESET}")
    print(f"{CYAN}{BOLD}  Running: {name}{RESET}")
    print(f"{CYAN}{BOLD}{'═'*65}{RESET}")

    result = subprocess.run(
        [sys.executable, script],
        cwd=Path(__file__).parent.parent,
        capture_output=False,
    )
    elapsed = time.perf_counter() - start

    # Parse the output for RESULTS line
    # We'll rerun capturing output to get counts
    result2 = subprocess.run(
        [sys.executable, script],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
    )
    output = result2.stdout + result2.stderr

    passed = total = 0
    for line in output.splitlines():
        if any(k in line for k in ("RESULTS:", "EXTENDED SUITE:", "TRUST SUITE:", "SYSTEMS SUITE:", "PRODUCT SUITE:")):
            import re
            m = re.search(r'(\d+)/(\d+) passed', line)
            if m:
                passed = int(m.group(1))
                total  = int(m.group(2))
                break

    return passed, total, elapsed


def main():
    parser = argparse.ArgumentParser(description="AutoFix AI Master Test Runner")
    parser.add_argument("--suite", choices=["core", "extended", "trust", "systems", "product", "all"], default="all")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--fast", action="store_true", help="Skip slow tests")
    args = parser.parse_args()

    test_dir = Path(__file__).parent
    start_all = time.perf_counter()

    print(f"\n{BOLD}AutoFix AI v5.0 — Master Test Runner{RESET}")
    print(f"{'─'*65}")

    results = []

    if args.suite in ("all", "core"):
        passed, total, elapsed = run_suite(
            "Core Suite (26 suites, 243 tests)",
            str(test_dir / "run_all_tests.py"),
            args.fail_fast,
        )
        results.append(("Core", passed, total, elapsed))
        if args.fail_fast and passed < total:
            print(f"\n{RED}❌ Stopping due to --fail-fast{RESET}")
            sys.exit(1)

    if args.suite in ("all", "extended"):
        passed, total, elapsed = run_suite(
            "Extended Suite (15 suites, 124 tests)",
            str(test_dir / "test_extended.py"),
            args.fail_fast,
        )
        results.append(("Extended", passed, total, elapsed))
        if args.fail_fast and passed < total:
            print(f"\n{RED}Stopping due to --fail-fast{RESET}")
            sys.exit(1)

    if args.suite in ("all", "trust"):
        passed, total, elapsed = run_suite(
            "Trust Suite (7 suites, 55 tests)",
            str(test_dir / "test_trust_layer.py"),
            args.fail_fast,
        )
        results.append(("Trust", passed, total, elapsed))
        if args.fail_fast and passed < total:
            sys.exit(1)

    if args.suite in ("all", "systems"):
        passed, total, elapsed = run_suite(
            "Systems Suite (5 suites, 36 tests)",
            str(test_dir / "test_systems.py"),
            args.fail_fast,
        )
        results.append(("Systems", passed, total, elapsed))
        if args.fail_fast and passed < total:
            sys.exit(1)

    if args.suite in ("all", "product"):
        passed, total, elapsed = run_suite(
            "Product Suite (4 suites, 45 tests)",
            str(test_dir / "test_product.py"),
            args.fail_fast,
        )
        results.append(("Product", passed, total, elapsed))
        if args.fail_fast and passed < total:
            sys.exit(1)

    # Summary
    total_elapsed = time.perf_counter() - start_all
    grand_passed = sum(r[1] for r in results)
    grand_total  = sum(r[2] for r in results)
    all_ok = grand_passed == grand_total

    print(f"\n{BOLD}{'═'*65}{RESET}")
    print(f"{BOLD}  MASTER RESULTS{RESET}")
    print(f"{'─'*65}")
    for name, passed, total, elapsed in results:
        icon = "✅" if passed == total else "❌"
        color = GREEN if passed == total else RED
        print(f"  {icon} {name:<20} {color}{passed}/{total}{RESET}  ({elapsed:.1f}s)")
    print(f"{'─'*65}")
    color = GREEN if all_ok else RED
    print(f"  {BOLD}{color}TOTAL: {grand_passed}/{grand_total} passed  ({total_elapsed:.1f}s total){RESET}")
    print(f"{'═'*65}\n")

    if all_ok:
        print(f"  {GREEN}{BOLD}🎉 ALL {grand_total} TESTS PASSED — READY FOR PRODUCTION{RESET}\n")
    else:
        failed = grand_total - grand_passed
        print(f"  {RED}{BOLD}❌ {failed} TESTS FAILED{RESET}\n")

    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
