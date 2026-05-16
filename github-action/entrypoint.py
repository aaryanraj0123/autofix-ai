#!/usr/bin/env python3
"""
AutoFix AI — GitHub Action Entrypoint
Reads traceback from file, calls the AutoFix API, writes outputs.

Environment variables (set by action.yml):
  AUTOFIX_API_URL          API base URL
  AUTOFIX_API_KEY          Authentication key
  AUTOFIX_TRACEBACK_FILE   Path to traceback file (piped from pytest)
  AUTOFIX_MAX_WAIT         Timeout in seconds
  AUTOFIX_GITHUB_TOKEN     GitHub token for PR comments
  AUTOFIX_AUTO_APPLY       Enable auto-apply for rule-engine hits
  GITHUB_REPOSITORY        owner/repo from GitHub Actions
  GITHUB_REF               refs/pull/N/merge
  GITHUB_OUTPUT            Output file for setting Action outputs
  GITHUB_STEP_SUMMARY      Summary file for GitHub Actions UI
"""
from __future__ import annotations
import json
import os
import sys
import time
import urllib.request
import urllib.error


def main() -> int:
    api_url   = os.environ.get("AUTOFIX_API_URL", "https://api.autofix.ai")
    api_key   = os.environ.get("AUTOFIX_API_KEY", "")
    tb_file   = os.environ.get("AUTOFIX_TRACEBACK_FILE", "/tmp/autofix_traceback.txt")
    max_wait  = int(os.environ.get("AUTOFIX_MAX_WAIT", "120"))
    gh_token  = os.environ.get("AUTOFIX_GITHUB_TOKEN", "")
    auto_app  = os.environ.get("AUTOFIX_AUTO_APPLY", "false").lower() == "true"
    gh_repo   = os.environ.get("GITHUB_REPOSITORY", "")
    gh_ref    = os.environ.get("GITHUB_REF", "")
    output_f  = os.environ.get("GITHUB_OUTPUT", "")
    summary_f = os.environ.get("GITHUB_STEP_SUMMARY", "")

    # ── Parse PR number from GITHUB_REF ──────────────────────────────────────
    pr_number: int | None = None
    try:
        if "/pull/" in gh_ref:
            pr_number = int(gh_ref.split("/pull/")[1].split("/")[0])
    except (ValueError, IndexError):
        pass

    # ── Read traceback file ───────────────────────────────────────────────────
    if not os.path.exists(tb_file) or os.path.getsize(tb_file) == 0:
        print(f"AutoFix AI: No traceback at {tb_file}")
        print("AutoFix AI: Add '| tee /tmp/autofix_traceback.txt' to your test command")
        print("AutoFix AI: Example: pytest 2>&1 | tee /tmp/autofix_traceback.txt; exit ${PIPESTATUS[0]}")
        _write_outputs(output_f, {"fix-status": "skipped", "fix-confidence": "0",
                                  "fix-layer": "none", "fix-cost-usd": "0.0",
                                  "fix-explanation": "No traceback file found"})
        return 0

    with open(tb_file, encoding="utf-8", errors="replace") as f:
        traceback_text = f.read(50_000)  # cap at 50KB

    print(f"AutoFix AI: Read {len(traceback_text)} bytes from {tb_file}")

    # ── Show traceback preview ────────────────────────────────────────────────
    lines = traceback_text.splitlines()
    error_line = next((l for l in lines if "Error:" in l), "")
    if error_line:
        print(f"AutoFix AI: Detected error: {error_line.strip()}")

    # ── Call AutoFix API ──────────────────────────────────────────────────────
    payload = json.dumps({
        "traceback":        traceback_text,
        "validation_level": "basic",
        "allow_auto_apply": auto_app,
        "github_repo":      gh_repo,
        "github_pr_number": pr_number,
    }).encode()

    req = urllib.request.Request(
        f"{api_url.rstrip('/')}/api/v1/repairs",
        data=payload,
        headers={
            "Content-Type":    "application/json",
            "X-API-Key":       api_key,
            "X-GitHub-Token":  gh_token,
            "X-Org-Auto-Apply": "true" if auto_app else "false",
            "Accept":          "text/event-stream",
            "User-Agent":      "autofix-action/1.0",
        },
        method="POST",
    )

    result: dict = {}
    deadline = time.time() + max_wait

    try:
        with urllib.request.urlopen(req, timeout=max_wait) as resp:
            if resp.status != 200:
                raise RuntimeError(f"API returned HTTP {resp.status}")

            buf = ""
            while time.time() < deadline:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                parts = buf.split("\n\n")
                buf = parts.pop()
                for part in parts:
                    data_line = next(
                        (l for l in part.split("\n") if l.startswith("data:")), None
                    )
                    if not data_line:
                        continue
                    try:
                        evt = json.loads(data_line[5:])
                        etype = evt.get("event", "")
                        print(f"  → {etype}")
                        if etype == "REPAIR_COMPLETE":
                            result = evt
                            break
                    except json.JSONDecodeError:
                        pass
                if result:
                    break

    except urllib.error.HTTPError as e:
        body = e.read(500).decode(errors="replace")
        print(f"AutoFix API error {e.code}: {body}", file=sys.stderr)
        result = {"status": "error", "explanation": f"HTTP {e.code}: {body[:100]}"}
    except urllib.error.URLError as e:
        print(f"AutoFix connection failed: {e.reason}", file=sys.stderr)
        result = {"status": "error", "explanation": str(e.reason)}
    except Exception as e:
        print(f"AutoFix unexpected error: {e}", file=sys.stderr)
        result = {"status": "error", "explanation": str(e)[:200]}

    if not result:
        result = {"status": "timeout", "explanation": f"No response within {max_wait}s"}

    # ── Write GitHub Action outputs ───────────────────────────────────────────
    status  = result.get("status", "unknown")
    conf    = float(result.get("confidence", 0))
    layer   = result.get("source_layer") or "none"
    cost    = float(result.get("llm_cost_usd", 0))
    explain = str(result.get("explanation", ""))[:200].replace("\n", " ")
    mode    = result.get("apply_mode", "suggest_only")
    patch   = result.get("patch", "")

    _write_outputs(output_f, {
        "fix-status":      status,
        "fix-confidence":  f"{conf:.4f}",
        "fix-layer":       layer,
        "fix-cost-usd":    f"{cost:.6f}",
        "fix-explanation": explain,
    })

    # ── Write step summary ────────────────────────────────────────────────────
    _write_summary(summary_f, result, status, conf, layer, cost, mode, patch, explain)

    # ── Print result ──────────────────────────────────────────────────────────
    icon = {"fixed": "✅", "failed": "❌", "out_of_scope": "⚪"}.get(status, "⚪")
    cost_str = f"${cost:.4f}" if cost > 0 else "$0.00"
    print(f"\nAutoFix AI: {icon} {status} | {layer} | {conf:.0%} confidence | {cost_str}")
    if explain:
        print(f"AutoFix AI: {explain}")

    return 0


def _write_outputs(output_file: str, outputs: dict[str, str]) -> None:
    if not output_file:
        return
    try:
        with open(output_file, "a") as f:
            for k, v in outputs.items():
                f.write(f"{k}={v}\n")
    except Exception as e:
        print(f"Warning: could not write outputs: {e}", file=sys.stderr)


def _write_summary(
    summary_file: str, result: dict,
    status: str, conf: float, layer: str,
    cost: float, mode: str, patch: str, explain: str,
) -> None:
    if not summary_file:
        return

    icons  = {"fixed": "✅", "failed": "❌", "out_of_scope": "⚪", "error": "🔴"}
    icon   = icons.get(status, "⚪")
    mode_s = {
        "safe_auto_apply": "🟢 **Auto-applied**",
        "llm_review":      "🟡 **Review required before applying**",
        "suggest_only":    "⚪ **Suggestion only**",
    }.get(mode, "⚪ **Suggestion only**")

    detail      = result.get("explanation_detail", {})
    root_cause  = detail.get("root_cause", "")
    cost_str    = f"${cost:.4f}" if cost > 0 else "$0.00"

    lines = [
        f"## {icon} AutoFix AI",
        "",
        f"**{mode_s}** · **{conf:.0%} confidence** · **{layer}** · {cost_str}",
        "",
    ]

    if root_cause:
        lines += ["### What broke", root_cause, ""]
    elif explain:
        lines += [f"*{explain}*", ""]

    if patch and patch.strip():
        lang = "diff" if patch.strip().startswith("---") else "bash"
        preview = patch[:1200]
        if len(patch) > 1200:
            preview += "\n# [...truncated — see full patch in AutoFix dashboard]"
        lines += [f"```{lang}", preview, "```", ""]

    if status == "out_of_scope":
        lines += [
            "> ℹ️ **Out of scope:** AutoFix v1 only repairs dependency, env var, lint, "
            "config drift, and obvious test errors. See [scope docs](https://docs.autofix.ai/scope).",
            "",
        ]

    lines += ["---", "*[AutoFix AI](https://autofix.ai) · [Dashboard](https://app.autofix.ai)*"]

    try:
        with open(summary_file, "a") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        print(f"Warning: could not write summary: {e}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
