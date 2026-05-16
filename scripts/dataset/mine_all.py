"""
AutoFix AI v5.0 — Dataset Mining Pipeline
Sources: Stack Overflow dump, GitHub commits, PyPI changelogs
Produces ShareGPT-formatted JSONL for fine-tuning.

Usage:
    python scripts/dataset/mine_all.py --source stackoverflow --limit 100000
    python scripts/dataset/mine_all.py --source github --limit 50000
    python scripts/dataset/mine_all.py --source pypi --limit 10000
"""
from __future__ import annotations
import argparse
import gzip
import json
import os
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterator

import httpx
import structlog

log = structlog.get_logger(__name__)

SYSTEM_PROMPT = """You are AutoFix AI. Generate a minimal Python bug fix as JSON:
{"patch": "unified diff or code replacement", "explanation": "one sentence", "confidence": 0.9}"""

TB_RE = re.compile(
    r"Traceback \(most recent call last\):.*?(?:[A-Z]\w*Error|Exception)[^\n]*",
    re.DOTALL
)
PY_CODE_RE = re.compile(r"<code>(.*?)</code>", re.DOTALL)
ENV_VAR_RE = re.compile(r"\b[A-Z][A-Z_0-9]{2,}\b")


def format_repair_sample(error: str, fix: str, explanation: str = "") -> dict:
    return {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": f"## Python Error\n```\n{error[:2000]}\n```"},
            {"role": "assistant", "content": json.dumps({
                "patch": fix[:1500],
                "explanation": explanation[:200] or "Applied fix",
                "confidence": 0.85,
            })},
        ]
    }


# ── Stack Overflow Mining ─────────────────────────────────────────────────────
class SODumpMiner:
    """
    Mine Python error→fix pairs from Stack Overflow XML dump.
    Download from: https://archive.org/details/stackexchange_20251231
    File: stackoverflow.com-Posts.7z (~30 GB compressed)
    """

    KNOWN_WATERMARKS = {
        "8a8a8a8a", "deadbeef",  # Add more from LunarWatcher's list
    }

    def __init__(self, posts_xml_path: str):
        self.path = posts_xml_path
        self._qa_index: dict[str, str] = {}  # question_id → accepted_answer_id

    def _has_python_traceback(self, body: str) -> bool:
        return bool(TB_RE.search(body)) and "python" in body.lower()

    def _extract_traceback(self, body: str) -> str | None:
        m = TB_RE.search(body)
        return m.group(0) if m else None

    def _is_watermarked(self, body: str) -> bool:
        """Filter SE-injected watermark rows (since late 2025)."""
        for wm in self.KNOWN_WATERMARKS:
            if wm in body:
                return True
        return False

    def _strip_html(self, html: str) -> str:
        """Minimal HTML → text conversion."""
        text = re.sub(r"<[^>]+>", " ", html)
        text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        return re.sub(r"\s+", " ", text).strip()

    def mine(self, limit: int = 100_000) -> Iterator[dict]:
        """Iterate over question→answer pairs with Python tracebacks."""
        log.info("so_mining_start", path=self.path, limit=limit)
        questions: dict[str, dict] = {}
        answers:   dict[str, dict] = {}

        # Two-pass: first collect all, then pair
        count = 0
        for _, elem in ET.iterparse(self.path, events=("end",)):
            if elem.tag != "row":
                elem.clear()
                continue

            post_type = elem.get("PostTypeId")
            body = elem.get("Body", "")
            score = int(elem.get("Score", 0))

            if self._is_watermarked(body):
                elem.clear()
                continue

            if post_type == "1":  # Question
                if "python" in (elem.get("Tags") or "").lower():
                    q_id = elem.get("Id", "")
                    accepted = elem.get("AcceptedAnswerId", "")
                    if accepted and self._has_python_traceback(body):
                        questions[q_id] = {
                            "body": self._strip_html(body),
                            "accepted_answer_id": accepted,
                            "traceback": self._extract_traceback(body),
                            "score": score,
                        }

            elif post_type == "2":  # Answer
                if score >= 1:
                    answers[elem.get("Id", "")] = {
                        "body": self._strip_html(body),
                        "score": score,
                    }

            elem.clear()
            if len(questions) >= limit * 2:
                break

        # Pair and yield
        for q_id, q in questions.items():
            ans_id = q["accepted_answer_id"]
            if ans_id not in answers:
                continue
            ans = answers[ans_id]

            # Extract code blocks from answer
            codes = PY_CODE_RE.findall(q["body"] + ans["body"])
            fix = "\n".join(codes[:3]) if codes else ans["body"][:800]

            if q["traceback"] and fix:
                yield format_repair_sample(q["traceback"], fix)
                count += 1
                if count >= limit:
                    break

        log.info("so_mining_done", count=count)


# ── GitHub Commit Mining ──────────────────────────────────────────────────────
class GitHubCommitMiner:
    """
    Mine Python bug fix commits using GitHub Search API.
    Uses GitHub token (free 5K req/hr with auth).
    """

    FIX_RE = re.compile(r"^(fix|bug|patch|hotfix|resolve|repair)[:\s]", re.I)

    def __init__(self, token: str | None = None):
        self.token = token or os.environ.get("GITHUB_TOKEN", "")
        self.headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            self.headers["Authorization"] = f"Bearer {self.token}"

    def mine(self, limit: int = 10_000) -> Iterator[dict]:
        """Mine fix commits via GitHub Search API."""
        log.info("github_mining_start", limit=limit)
        count = 0

        # Query GitHub for Python fix commits
        queries = [
            "fix ModuleNotFoundError language:Python",
            "fix ImportError language:Python",
            "fix AttributeError language:Python",
            "fix TypeError language:Python",
            "fix KeyError language:Python",
        ]

        for query in queries:
            if count >= limit:
                break
            try:
                page = 1
                while count < limit:
                    url = "https://api.github.com/search/commits"
                    params = {
                        "q": query,
                        "per_page": 100,
                        "page": page,
                        "sort": "committer-date",
                    }
                    resp = httpx.get(url, headers={
                        **self.headers,
                        "Accept": "application/vnd.github.cloak-preview+json",
                    }, params=params, timeout=30)

                    if resp.status_code == 403:  # rate limit
                        wait = int(resp.headers.get("X-RateLimit-Reset", time.time() + 60)) - int(time.time()) + 5
                        log.warning("github_rate_limit", wait_secs=wait)
                        time.sleep(min(wait, 120))
                        continue

                    resp.raise_for_status()
                    items = resp.json().get("items", [])
                    if not items:
                        break

                    for item in items:
                        commit = item.get("commit", {})
                        message = commit.get("message", "")

                        if self.FIX_RE.match(message):
                            # Try to get the patch
                            sha = item.get("sha", "")
                            repo = item.get("repository", {}).get("full_name", "")
                            patch = self._get_patch(repo, sha)
                            if patch:
                                yield format_repair_sample(
                                    f"Commit: {message[:200]}",
                                    patch,
                                    message[:100]
                                )
                                count += 1

                        if count >= limit:
                            break

                    page += 1
                    time.sleep(0.5)

            except Exception as e:
                log.warning("github_query_failed", query=query, error=str(e))

        log.info("github_mining_done", count=count)

    def _get_patch(self, repo: str, sha: str) -> str | None:
        """Fetch unified diff for a commit."""
        if not repo or not sha:
            return None
        try:
            url = f"https://api.github.com/repos/{repo}/commits/{sha}"
            resp = httpx.get(url, headers={
                **self.headers,
                "Accept": "application/vnd.github.diff",
            }, timeout=15)
            if resp.status_code == 200:
                diff = resp.text
                # Filter to Python files only
                py_diff = self._filter_python_diff(diff)
                return py_diff[:2000] if py_diff else None
        except Exception:
            pass
        return None

    def _filter_python_diff(self, diff: str) -> str:
        """Keep only .py file hunks from a diff."""
        lines = diff.splitlines()
        result = []
        keep = False
        for line in lines:
            if line.startswith("diff --git"):
                keep = ".py " in line
            if keep:
                result.append(line)
        return "\n".join(result)


# ── PyPI Changelog Mining ─────────────────────────────────────────────────────
class PyPIChangelogMiner:
    """
    Mine bug fix entries from PyPI package changelogs.
    Fetches CHANGELOG.md from GitHub for top Python packages.
    """

    TOP_PACKAGES = [
        "requests", "flask", "django", "sqlalchemy", "celery",
        "pandas", "numpy", "pytest", "fastapi", "pydantic",
        "redis", "boto3", "httpx", "aiohttp", "click",
    ]

    def mine(self, limit: int = 5_000) -> Iterator[dict]:
        count = 0
        for pkg in self.TOP_PACKAGES:
            if count >= limit:
                break
            try:
                yield from self._mine_package(pkg, limit - count)
                count += sum(1 for _ in self._mine_package(pkg, 1))
            except Exception as e:
                log.warning("pypi_mine_failed", package=pkg, error=str(e))

    def _mine_package(self, package: str, limit: int) -> Iterator[dict]:
        """Mine bug fixes from package CHANGELOG."""
        # Get GitHub repo from PyPI metadata
        resp = httpx.get(f"https://pypi.org/pypi/{package}/json", timeout=10)
        if resp.status_code != 200:
            return
        data = resp.json()
        info = data.get("info", {})
        repo_url = info.get("project_urls", {}).get("Repository", "") or info.get("home_page", "")

        if "github.com" not in repo_url:
            return

        # Extract owner/repo
        m = re.search(r"github\.com/([^/]+/[^/\s]+)", repo_url)
        if not m:
            return
        repo = m.group(1).rstrip("/").replace(".git", "")

        # Fetch CHANGELOG
        for changelog_path in ["CHANGELOG.md", "CHANGES.md", "HISTORY.md", "CHANGELOG.rst"]:
            try:
                raw_url = f"https://raw.githubusercontent.com/{repo}/main/{changelog_path}"
                resp = httpx.get(raw_url, timeout=10)
                if resp.status_code == 200:
                    yield from self._parse_changelog(resp.text, package, limit)
                    return
            except Exception:
                continue

    def _parse_changelog(self, text: str, package: str, limit: int) -> Iterator[dict]:
        """Extract bug fix entries from changelog text."""
        fix_re = re.compile(r"(?:^|\n)[-*]\s*(fix|bug|patch|resolve)[^.]*\.", re.I)
        for m in fix_re.finditer(text[:50_000]):
            fix_desc = m.group(0).strip("- *\n")
            yield format_repair_sample(
                f"{package} bug fix: {fix_desc[:200]}",
                f"# Fix for {package}\n# {fix_desc}\n",
                fix_desc[:100]
            )


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="AutoFix AI dataset mining")
    parser.add_argument("--source", choices=["stackoverflow", "github", "pypi", "all"], default="all")
    parser.add_argument("--limit", type=int, default=10_000)
    parser.add_argument("--output", default="data/repair_dataset.jsonl")
    parser.add_argument("--so-dump", default="stackoverflow.com-Posts.xml")
    args = parser.parse_args()

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    total = 0
    with open(output, "w", encoding="utf-8") as f:
        if args.source in ("stackoverflow", "all"):
            if Path(args.so_dump).exists():
                miner = SODumpMiner(args.so_dump)
                for sample in miner.mine(args.limit):
                    f.write(json.dumps(sample, ensure_ascii=False) + "\n")
                    total += 1
            else:
                log.warning("so_dump_missing", path=args.so_dump,
                            hint="Download from https://archive.org/details/stackexchange_20251231")

        if args.source in ("github", "all"):
            miner = GitHubCommitMiner()
            for sample in miner.mine(args.limit):
                f.write(json.dumps(sample, ensure_ascii=False) + "\n")
                total += 1

        if args.source in ("pypi", "all"):
            miner = PyPIChangelogMiner()
            for sample in miner.mine(min(args.limit, 5_000)):
                f.write(json.dumps(sample, ensure_ascii=False) + "\n")
                total += 1

    log.info("mining_complete", total=total, output=str(output))
    print(f"\n✓ Mined {total:,} samples → {output}")
    print(f"  Use for fine-tuning: python scripts/finetune/colab_qlora.py")


if __name__ == "__main__":
    main()
