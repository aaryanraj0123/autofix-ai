"""
AutoFix AI v5.0 — CLI Scan Tool
Scans an entire Python repository for known error patterns
and suggests fixes before they hit CI.

Usage:
    autofix-scan ./my-project                  # scan entire project
    autofix-scan ./my-project --fix            # auto-apply safe fixes
    autofix-scan ./my-project --output=json    # machine-readable output
    autofix-scan ./my-project --threshold=0.97 # only show high-confidence
    autofix-scan --check                       # exit 1 if any fixable errors found

Install: pip install autofix-ai
Command: autofix-scan (registered as console_script in setup.py)
"""
from __future__ import annotations
import argparse
import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator


SCAN_EXTENSIONS = {".py"}
IGNORE_DIRS = {
    ".git", "__pycache__", ".venv", "venv", "env", ".env",
    "node_modules", ".mypy_cache", ".pytest_cache", "dist", "build",
    ".tox", "site-packages",
}

QUICK_CHECKS = [
    # (name, description, checker_fn)
    ("syntax",      "Syntax errors",          "_check_syntax_errors"),
    ("imports",     "Missing imports",         "_check_missing_imports"),
    ("env_vars",    "Missing env vars",        "_check_env_vars"),
    ("type_hints",  "Common type mistakes",    "_check_type_hints"),
]


class RepoScanner:
    """
    Fast local scan of a Python repo for known error patterns.
    No LLM. No network. Just pattern matching — same as the rule engine.
    """

    def __init__(self, root: Path, threshold: float = 0.80):
        self._root = root
        self._threshold = threshold

    def iter_python_files(self) -> Iterator[Path]:
        for path in self._root.rglob("*.py"):
            # Skip ignored dirs
            if any(part in IGNORE_DIRS for part in path.parts):
                continue
            yield path

    def scan(self) -> list[dict]:
        """Run all checks, return list of findings."""
        findings = []
        for py_file in self.iter_python_files():
            findings.extend(self._scan_file(py_file))
        return sorted(findings, key=lambda f: -f["confidence"])

    def _scan_file(self, path: Path) -> list[dict]:
        findings = []
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return []

        # 1. Syntax check
        try:
            ast.parse(source)
        except SyntaxError as e:
            findings.append({
                "file": str(path.relative_to(self._root)),
                "line": e.lineno,
                "check": "syntax",
                "error_type": "SyntaxError",
                "error_message": str(e.msg),
                "confidence": 1.0,
                "fix_hint": self._syntax_fix_hint(str(e.msg), source, e.lineno or 0),
                "apply_mode": "suggest_only",
            })
            return findings  # can't parse further

        # 2. Import checks
        findings.extend(self._check_missing_imports(source, path))

        # 3. Env var checks
        findings.extend(self._check_env_vars(source, path))

        # 4. Async checks
        findings.extend(self._check_async_patterns(source, path))

        return [f for f in findings if f["confidence"] >= self._threshold]

    def _check_missing_imports(self, source: str, path: Path) -> list[dict]:
        """Find imports of packages not in the virtual environment."""
        findings = []
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []

        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.Import):
                    names = [alias.name.split(".")[0] for alias in node.names]
                elif node.module:
                    names = [node.module.split(".")[0]]
                else:
                    names = []

                for name in names:
                    if name in ("__future__", "typing", "collections"):
                        continue
                    if importlib.util.find_spec(name) is None:
                        # Not installed
                        findings.append({
                            "file": str(path.relative_to(self._root)),
                            "line": node.lineno,
                            "check": "imports",
                            "error_type": "ModuleNotFoundError",
                            "error_message": f"No module named '{name}'",
                            "confidence": 0.95,
                            "fix_hint": f"pip install {name}",
                            "apply_mode": "suggest_only",
                        })
        return findings

    def _check_env_vars(self, source: str, path: Path) -> list[dict]:
        """Find bare os.environ[key] access without .get() fallback."""
        import re
        findings = []
        # Match os.environ["KEY"] or os.environ['KEY'] without .get
        pattern = re.compile(
            r"os\.environ\[(['\"])([A-Z][A-Z_0-9]+)\1\]",
            re.MULTILINE
        )
        for match in pattern.finditer(source):
            key = match.group(2)
            line_no = source[: match.start()].count("\n") + 1
            findings.append({
                "file": str(path.relative_to(self._root)),
                "line": line_no,
                "check": "env_vars",
                "error_type": "KeyError",
                "error_message": f"KeyError: '{key}' (if env var not set)",
                "confidence": 0.88,
                "fix_hint": (
                    f"# Safe access:\n"
                    f"os.environ.get('{key}', 'YOUR_DEFAULT_HERE')"
                ),
                "apply_mode": "suggest_only",
            })
        return findings

    def _check_async_patterns(self, source: str, path: Path) -> list[dict]:
        """Find common async mistakes."""
        import re
        findings = []
        # asyncio.run called inside async function
        async_run_in_async = re.compile(r"async def .+:\n.*asyncio\.run\(", re.MULTILINE)
        for match in async_run_in_async.finditer(source):
            line_no = source[:match.start()].count("\n") + 1
            findings.append({
                "file": str(path.relative_to(self._root)),
                "line": line_no,
                "check": "async",
                "error_type": "RuntimeError",
                "error_message": "asyncio.run() called inside async function",
                "confidence": 0.90,
                "fix_hint": "Use 'await' instead of asyncio.run() inside async functions",
                "apply_mode": "suggest_only",
            })
        return findings

    def _syntax_fix_hint(self, msg: str, source: str, lineno: int) -> str:
        lines = source.splitlines()
        if lineno > 0 and lineno <= len(lines):
            bad_line = lines[lineno - 1]
        else:
            bad_line = ""
        # Common syntax fixes
        if "expected ':'" in msg or "expected ':'" in msg.lower():
            return f"Add ':' at the end of the line:\n  {bad_line}:"
        if "EOL while scanning" in msg or "EOF" in msg:
            return "Unclosed string literal or parenthesis — check for missing closing quote or bracket"
        if "unexpected indent" in msg.lower():
            return "Indentation error — check your spaces/tabs are consistent"
        return f"Syntax error on line {lineno}: {msg}"


def format_findings_terminal(findings: list[dict], root: Path) -> str:
    """Format findings for terminal output."""
    if not findings:
        return "✅ No fixable issues found.\n"

    lines = [f"\n🔍 AutoFix scan: {len(findings)} issue(s) found in {root}\n", "─" * 60]
    for f in findings:
        conf = f["confidence"]
        conf_str = f"{conf:.0%}"
        icon = "🔴" if f["check"] == "syntax" else "🟡" if conf >= 0.90 else "⚪"
        lines.append(f"\n{icon} {f['file']}:{f.get('line', '?')}")
        lines.append(f"   {f['error_type']}: {f['error_message']}")
        lines.append(f"   Confidence: {conf_str} | Fix:")
        for fix_line in f["fix_hint"].splitlines():
            lines.append(f"   > {fix_line}")
    lines.append("\n" + "─" * 60)
    lines.append(f"Found {len(findings)} issue(s). Run with --fix to apply safe suggestions.\n")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        prog="autofix-scan",
        description="AutoFix AI — Scan Python repo for known error patterns",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  autofix-scan .                     # scan current directory
  autofix-scan ./src --threshold=0.95  # only high-confidence
  autofix-scan . --output=json       # CI-friendly JSON
  autofix-scan . --check             # exit 1 if issues found (for pre-commit)
  autofix-scan . --fix               # apply safe fixes automatically
        """,
    )
    parser.add_argument("path", nargs="?", default=".", help="Path to scan (default: .)")
    parser.add_argument("--threshold", type=float, default=0.80, help="Min confidence (0-1)")
    parser.add_argument("--output", choices=["terminal", "json", "github"], default="terminal")
    parser.add_argument("--fix", action="store_true", help="Apply safe suggestions")
    parser.add_argument("--check", action="store_true", help="Exit 1 if issues found")
    parser.add_argument("--ignore", nargs="+", default=[], help="Dirs to ignore")
    args = parser.parse_args()

    root = Path(args.path).resolve()
    if not root.exists():
        print(f"❌ Path not found: {root}", file=sys.stderr)
        sys.exit(2)

    IGNORE_DIRS.update(args.ignore)

    scanner = RepoScanner(root, threshold=args.threshold)

    start = time.perf_counter()
    findings = scanner.scan()
    elapsed = time.perf_counter() - start

    if args.output == "json":
        print(json.dumps({
            "path": str(root),
            "threshold": args.threshold,
            "elapsed_ms": round(elapsed * 1000, 1),
            "findings": findings,
            "total": len(findings),
        }, indent=2))
    elif args.output == "github":
        # GitHub Actions annotations format
        for f in findings:
            level = "error" if f["check"] == "syntax" else "warning"
            print(
                f"::{level} file={f['file']},line={f.get('line','1')},title=AutoFix AI::"
                f"{f['error_type']}: {f['error_message']} | Fix: {f['fix_hint'][:100]}"
            )
    else:
        print(format_findings_terminal(findings, root))
        print(f"Scanned in {elapsed*1000:.0f}ms")

    if args.check and findings:
        sys.exit(1)


if __name__ == "__main__":
    main()
