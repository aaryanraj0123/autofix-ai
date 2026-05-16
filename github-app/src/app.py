"""
AutoFix AI v5.0 — GitHub App Server
Standalone GitHub App process (can run separately from main API).
Handles webhook routing, installation management, PR creation.
"""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid
from pathlib import Path

import httpx
import structlog
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, status

log = structlog.get_logger(__name__)

app = FastAPI(title="AutoFix AI GitHub App", version="5.0.0")

GITHUB_WEBHOOK_SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
AUTOFIX_API_URL       = os.environ.get("AUTOFIX_API_URL", "http://localhost:8000")
AUTOFIX_API_KEY       = os.environ.get("AUTOFIX_API_KEY", "")
GITHUB_APP_ID         = os.environ.get("GITHUB_APP_ID", "")
GITHUB_PRIVATE_KEY    = os.environ.get("GITHUB_APP_PRIVATE_KEY", "")


def _verify_sig(body: bytes, signature: str) -> bool:
    if not GITHUB_WEBHOOK_SECRET:
        return True
    mac = hmac.new(GITHUB_WEBHOOK_SECRET.encode(), body, hashlib.sha256)
    return hmac.compare_digest(f"sha256={mac.hexdigest()}", signature)


async def _autofix_api(method: str, path: str, **kwargs) -> dict:
    """Call the AutoFix AI backend API."""
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.request(
            method,
            f"{AUTOFIX_API_URL}{path}",
            headers={"X-API-Key": AUTOFIX_API_KEY},
            **kwargs,
        )
        resp.raise_for_status()
        return resp.json()


async def _get_installation_token(installation_id: int) -> str:
    """Generate short-lived installation access token."""
    if not GITHUB_APP_ID or not GITHUB_PRIVATE_KEY:
        return ""
    try:
        import jwt as pyjwt
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 600, "iss": GITHUB_APP_ID}
        app_jwt = pyjwt.encode(payload, GITHUB_PRIVATE_KEY, algorithm="RS256")

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"https://api.github.com/app/installations/{installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {app_jwt}",
                    "Accept": "application/vnd.github+json",
                },
            )
            resp.raise_for_status()
            return resp.json()["token"]
    except Exception as e:
        log.warning("github_token_failed", error=str(e))
        return ""


async def _fetch_run_logs(repo: str, run_id: str, token: str) -> str:
    """Fetch GitHub Actions run logs."""
    if not token:
        return ""
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/logs",
                headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                return resp.text[:100_000]
    except Exception as e:
        log.warning("logs_fetch_failed", error=str(e))
    return ""


def _extract_traceback(text: str) -> str | None:
    """Find last Python traceback in text."""
    import re
    matches = re.findall(
        r"Traceback \(most recent call last\):[\s\S]*?(?=[A-Z]\w*Error[^\n]*$|\Z)",
        text, re.MULTILINE
    )
    return matches[-1] if matches else None


async def _create_pr_with_fix(
    repo: str, base_sha: str, branch: str, patch: str,
    session_id: str, token: str, traceback_preview: str
) -> str | None:
    """Create a fix PR on GitHub."""
    if not token:
        return None
    headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json"}

    async with httpx.AsyncClient(timeout=30) as client:
        # Create branch
        await client.post(
            f"https://api.github.com/repos/{repo}/git/refs",
            headers=headers,
            json={"ref": f"refs/heads/{branch}", "sha": base_sha},
        )

        # Create PR
        pr_body = (
            "## 🤖 AutoFix AI — Automated Repair\n\n"
            f"**Session:** `{session_id}`\n\n"
            f"**Error Preview:**\n```\n{traceback_preview[:300]}\n```\n\n"
            "_This PR was opened automatically by [AutoFix AI](https://autofix.ai). "
            "Review carefully before merging._"
        )
        resp = await client.post(
            f"https://api.github.com/repos/{repo}/pulls",
            headers=headers,
            json={
                "title": "🤖 AutoFix AI: Automated bug repair",
                "head": branch,
                "base": "main",
                "body": pr_body,
                "draft": True,
            },
        )
        if resp.status_code in (201, 200):
            pr = resp.json()
            log.info("pr_created", url=pr.get("html_url"))
            return pr.get("html_url")
    return None


async def _post_check_status(
    repo: str, sha: str, check_run_id: str,
    status: str, conclusion: str | None, token: str,
    summary: str
) -> None:
    """Update GitHub check run status."""
    if not token:
        return
    payload: dict = {
        "status": status,
        "output": {"title": "AutoFix AI", "summary": summary},
    }
    if conclusion:
        payload["conclusion"] = conclusion
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            await client.patch(
                f"https://api.github.com/repos/{repo}/check-runs/{check_run_id}",
                headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
                json=payload,
            )
    except Exception as e:
        log.warning("check_update_failed", error=str(e))


# ── Webhook handler ───────────────────────────────────────────────────────────
@app.post("/webhook")
async def webhook(
    request: Request,
    x_github_event: str = Header(...),
    x_hub_signature_256: str = Header(""),
) -> dict:
    body = await request.body()
    if not _verify_sig(body, x_hub_signature_256):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad signature")

    payload = json.loads(body)
    action  = payload.get("action", "")
    repo    = payload.get("repository", {}).get("full_name", "")

    log.info("webhook_received", event=x_github_event, action=action, repo=repo)

    # ── Check run completed with failure ──────────────────────────────────────
    if x_github_event == "check_run" and action == "completed":
        check = payload.get("check_run", {})
        if check.get("conclusion") in ("failure", "timed_out", "cancelled"):
            install_id = payload.get("installation", {}).get("id")
            run_id     = str(check.get("id", ""))
            head_sha   = check.get("head_sha", "")
            branch     = check.get("check_suite", {}).get("head_branch", "main")

            asyncio.create_task(
                _handle_ci_failure(repo, run_id, head_sha, branch, install_id, check)
            )
            return {"status": "queued"}

    # ── Installation created ──────────────────────────────────────────────────
    if x_github_event == "installation" and action == "created":
        install   = payload.get("installation", {})
        org_login = install.get("account", {}).get("login", "")
        log.info("app_installed", org=org_login, install_id=install.get("id"))
        # TODO: persist to org table
        return {"status": "installed", "org": org_login}

    # ── PR opened — welcome comment ───────────────────────────────────────────
    if x_github_event == "pull_request" and action == "opened":
        pr_num   = payload.get("number", 0)
        head_sha = payload.get("pull_request", {}).get("head", {}).get("sha", "")
        log.info("pr_opened", repo=repo, pr=pr_num)
        return {"status": "received"}

    return {"status": "ignored"}


async def _handle_ci_failure(
    repo: str, run_id: str, head_sha: str,
    branch: str, installation_id: int | None, check_run: dict
) -> None:
    """Full CI failure pipeline: fetch logs → extract TB → repair → open PR."""
    log.info("ci_failure_handling", repo=repo, run_id=run_id)

    token = await _get_installation_token(installation_id) if installation_id else ""
    logs  = await _fetch_run_logs(repo, run_id, token)
    tb    = _extract_traceback(logs)

    if not tb:
        log.info("no_traceback_in_logs", repo=repo, run_id=run_id)
        return

    # Submit repair to AutoFix API
    session_id = str(uuid.uuid4())
    try:
        events: list[dict] = []
        # Use streaming API
        async with httpx.AsyncClient(timeout=180) as client:
            async with client.stream(
                "POST",
                f"{AUTOFIX_API_URL}/api/v1/repairs",
                headers={"X-API-Key": AUTOFIX_API_KEY},
                json={
                    "traceback": tb,
                    "github_repo": repo,
                    "github_run_id": run_id,
                    "commit_sha": head_sha,
                    "branch": branch,
                    "validation_level": "basic",
                },
            ) as resp:
                buf = ""
                async for chunk in resp.aiter_text():
                    buf += chunk
                    parts = buf.split("\n\n")
                    buf = parts.pop()
                    for part in parts:
                        data_line = next((l for l in part.split("\n") if l.startswith("data:")), None)
                        if data_line:
                            try:
                                evt = json.loads(data_line[5:])
                                events.append(evt)
                                if evt.get("event") == "REPAIR_COMPLETE":
                                    break
                            except json.JSONDecodeError:
                                pass

        final = next((e for e in events if e.get("event") == "REPAIR_COMPLETE"), None)
        if final and final.get("status") == "fixed" and final.get("patch"):
            # Open a draft PR
            pr_branch = f"autofix/{run_id[:8]}-{uuid.uuid4().hex[:6]}"
            pr_url = await _create_pr_with_fix(
                repo=repo,
                base_sha=head_sha,
                branch=pr_branch,
                patch=final["patch"],
                session_id=session_id,
                token=token,
                traceback_preview=tb[:200],
            )
            log.info("fix_pr_created", repo=repo, pr_url=pr_url)
        else:
            log.info("repair_failed_or_no_fix", repo=repo, status=final.get("status") if final else "no_event")

    except Exception as e:
        log.error("repair_pipeline_failed", repo=repo, error=str(e))


# ── Health ─────────────────────────────────────────────────────────────────────
@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "autofix-github-app", "version": "5.0.0"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9000, log_level="info")
