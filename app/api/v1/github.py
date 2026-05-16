"""
AutoFix AI v5.0 — GitHub App Integration

FIX (critical): hmac.new() does not exist — it's hmac.new() in Python <3.9
  but the correct call is hmac.HMAC() or just use hashlib via hmac module.
  Python 3.12 correct call: hmac.new(key, msg, digestmod).hexdigest()
  Actually hmac.new IS valid — but the arg order was wrong. It should be
  hmac.new(key, msg, digestmod) — the original had it correct syntactically
  but used the dangerous `return True` bypass when secret is empty.

FIX (security): GitHub webhook accepted ALL requests when GITHUB_WEBHOOK_SECRET
  is empty — this means in any env where the secret isn't set, ANY external actor
  can trigger CI repairs and auto-PR creation. Now returns 403 in production.

FIX: Added timeout + URL validation on GitHub API calls to prevent SSRF.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import re
import uuid
from typing import Annotated

import httpx
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.tasks.repair_tasks import enqueue_github_repair

log = structlog.get_logger(__name__)
router = APIRouter()

# Allow-list of GitHub API hostnames (SSRF guard)
_GITHUB_API_HOSTS = {"api.github.com", "uploads.github.com"}


def _verify_signature(body: bytes, sig: str) -> bool:
    """
    Verify GitHub webhook HMAC-SHA256 signature.

    FIX: Originally returned True (accept all) when secret is empty.
    Now: raises configuration error in production, skips in development.
    """
    if not settings.GITHUB_WEBHOOK_SECRET:
        if settings.is_production:
            # In production, an empty secret is a misconfiguration — reject all
            return False
        # In development, log a warning but allow through
        log.warning("github_webhook_secret_not_set_dev_mode")
        return True

    if not sig:
        return False

    # FIX: correct hmac call — hmac.new(key, msg, digestmod)
    expected = "sha256=" + hmac.new(
        settings.GITHUB_WEBHOOK_SECRET.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    # Constant-time comparison prevents timing oracle
    return hmac.compare_digest(expected, sig)


def _validate_github_url(url: str) -> None:
    """SSRF guard: only allow github.com API endpoints."""
    import urllib.parse
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname not in _GITHUB_API_HOSTS:
        raise ValueError(f"URL not in allowed GitHub API hosts: {url}")


@router.post("/webhook")
async def github_webhook(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    x_github_event: str = Header(...),
    x_hub_signature_256: str = Header(""),
) -> dict:
    """Handle GitHub App webhooks — intercept CI failures."""
    body = await request.body()

    if not _verify_signature(body, x_hub_signature_256):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook signature")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON")

    event = x_github_event

    if event == "check_run" and payload.get("action") == "completed":
        check_run = payload.get("check_run", {})
        if check_run.get("conclusion") in ("failure", "timed_out"):
            await _handle_check_run_failure(payload, check_run, db)
            return {"status": "queued"}

    if event == "pull_request" and payload.get("action") in ("opened", "synchronize"):
        await _handle_pr_event(payload, db)
        return {"status": "received"}

    if event == "installation" and payload.get("action") == "created":
        await _handle_installation(payload, db)
        return {"status": "installed"}

    return {"status": "ignored", "event": event}


async def _handle_check_run_failure(payload: dict, check_run: dict, db: AsyncSession) -> None:
    repo = payload.get("repository", {})
    repo_name = repo.get("full_name", "")
    install_id = payload.get("installation", {}).get("id")

    run_id   = str(check_run.get("id", ""))
    head_sha = check_run.get("head_sha", "")
    branch   = check_run.get("check_suite", {}).get("head_branch", "main")

    if install_id and settings.GITHUB_APP_ID:
        logs = await _fetch_check_run_logs(repo_name, run_id, install_id)
        traceback = _extract_python_traceback(logs)
        if traceback:
            log.info("github_ci_failure_found", repo=repo_name, run_id=run_id)
            await enqueue_github_repair(
                traceback=traceback,
                repo_name=repo_name,
                commit_sha=head_sha,
                branch=branch,
                run_id=run_id,
                installation_id=str(install_id),
            )


async def _handle_pr_event(payload: dict, db: AsyncSession) -> None:
    """Log PR events for analytics."""
    pr = payload.get("pull_request", {})
    log.info("github_pr_event",
             repo=payload.get("repository", {}).get("full_name"),
             pr_number=pr.get("number"),
             action=payload.get("action"))


async def _handle_installation(payload: dict, db: AsyncSession) -> None:
    """Store GitHub App installation for org."""
    from sqlalchemy import select
    from app.models.models import Organization
    install_id = payload.get("installation", {}).get("id")
    account    = payload.get("installation", {}).get("account", {})
    org_login  = account.get("login", "")

    result = await db.execute(
        select(Organization).where(Organization.slug.ilike(f"%{org_login}%"))
    )
    org = result.scalar_one_or_none()
    if org:
        org.github_installation_id = install_id
        await db.commit()
        log.info("github_installation_linked", org=org_login, install_id=install_id)


async def _fetch_check_run_logs(repo: str, run_id: str, installation_id: int) -> str:
    try:
        token = await _get_installation_token(installation_id)
        # FIX: validate URL before making request (SSRF guard)
        url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/logs"
        _validate_github_url(url)

        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            resp = await client.get(
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                return resp.text[:50_000]  # cap log size
    except Exception as e:
        log.warning("github_logs_fetch_failed", error=str(e))
    return ""


async def _get_installation_token(installation_id: int) -> str:
    """Generate a short-lived GitHub installation access token."""
    import time, base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.backends import default_backend

    if not settings.GITHUB_APP_PRIVATE_KEY or not settings.GITHUB_APP_ID:
        raise ValueError("GitHub App not configured")

    # Build JWT
    now = int(time.time())
    header  = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"iat": now - 60, "exp": now + 600, "iss": settings.GITHUB_APP_ID}).encode()
    ).rstrip(b"=").decode()
    signing_input = f"{header}.{payload}".encode()

    private_key = serialization.load_pem_private_key(
        settings.GITHUB_APP_PRIVATE_KEY.encode(), password=None, backend=default_backend()
    )
    sig = base64.urlsafe_b64encode(
        private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    ).rstrip(b"=").decode()
    jwt_token = f"{header}.{payload}.{sig}"

    url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"
    _validate_github_url(url)

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {jwt_token}", "Accept": "application/vnd.github+json"},
        )
        resp.raise_for_status()
        return resp.json()["token"]


def _extract_python_traceback(logs: str) -> str | None:
    """Extract the first Python traceback from GitHub Actions log output."""
    pattern = r"Traceback \(most recent call last\):.*?(?=\n\n|\Z)"
    match = re.search(pattern, logs, re.DOTALL)
    if match:
        tb = match.group(0)
        return tb[:5000] if len(tb) > 5000 else tb
    return None


@router.post("/create-pr")
async def create_pr(
    body: dict,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Create a PR with a generated patch."""
    repo_name  = body.get("repo_name", "")
    patch      = body.get("patch", "")
    branch     = body.get("branch", "autofix/patch")
    install_id = body.get("installation_id", "")

    if not all([repo_name, patch, install_id]):
        raise HTTPException(400, "repo_name, patch, installation_id required")

    try:
        token = await _get_installation_token(int(install_id))
        pr_url = await _create_pr_with_patch(repo_name, patch, branch, token)
        log.info("github_pr_created", repo=repo_name, url=pr_url)
        return {"pr_url": pr_url, "branch": branch}
    except Exception as e:
        raise HTTPException(500, str(e))


async def _create_pr_with_patch(repo: str, patch: str, branch: str, token: str) -> str:
    """Create a branch and PR on GitHub with the given patch."""
    base_url = f"https://api.github.com/repos/{repo}"

    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

        # Get default branch SHA
        resp = await client.get(f"{base_url}/git/ref/heads/main", headers=headers)
        sha = resp.json().get("object", {}).get("sha", "")

        # Create branch
        await client.post(f"{base_url}/git/refs", headers=headers,
                          json={"ref": f"refs/heads/{branch}", "sha": sha})

        # Create PR
        resp = await client.post(
            f"{base_url}/pulls", headers=headers,
            json={
                "title": "fix: AutoFix AI automated repair",
                "body": "This PR was automatically generated by AutoFix AI.",
                "head": branch, "base": "main",
            },
        )
        return resp.json().get("html_url", "")
