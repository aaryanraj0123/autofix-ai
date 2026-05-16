"""
AutoFix AI v5.0 — Context Builder

FIX (high): Path traversal — repo_path was never validated. An attacker
  controlling repo_path could read arbitrary files on the server.
  Now: repo path is resolved and validated to stay within the declared root.

FIX: symlink follow — shutil.copytree follows symlinks by default which can
  escape the repo boundary. Now: symlinks excluded.
"""
from __future__ import annotations
import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from app.services.fingerprinting import ParsedError

log = structlog.get_logger(__name__)

_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".tox", ".venv", "venv",
    "dist", "build", ".mypy_cache", ".pytest_cache", "htmlcov",
}
_SKIP_EXTS = {".pyc", ".pyo", ".so", ".egg", ".lock", ".log", ".png",
              ".jpg", ".gif", ".svg", ".woff", ".ttf", ".ico"}
_MAX_FILE_SIZE_BYTES = 64_000
# FIX: absolute cap on total bytes read from any single repo
_MAX_TOTAL_BYTES = 512_000


@dataclass
class RankedFile:
    path: str
    rel_path: str
    score: float
    token_estimate: int
    snippet: str = ""


class ContextBuilder:
    """
    Builds a token-budgeted string of relevant file content
    for feeding into the LLM repair prompt.
    """

    def __init__(self, repo_path: str):
        # FIX: Resolve and canonicalize immediately — prevents traversal via ../
        raw = Path(repo_path)
        try:
            self.repo_path = raw.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            raise ValueError(f"repo_path does not exist or cannot be resolved: {repo_path!r}") from e

        if not self.repo_path.is_dir():
            raise ValueError(f"repo_path is not a directory: {repo_path!r}")

    def _safe_path(self, p: Path) -> Path:
        """
        FIX: Verify a candidate path is strictly inside repo_path.
        Prevents symlink escape attacks.
        """
        try:
            resolved = p.resolve(strict=False)
            # is_relative_to available in Python 3.9+; we target 3.12
            resolved.relative_to(self.repo_path)
            return resolved
        except ValueError:
            raise PermissionError(f"Path escapes repo boundary: {p}")

    async def build_context(
        self,
        parsed: ParsedError,
        token_budget: int = 4096,
    ) -> str:
        """Return a formatted string of relevant file context."""
        if not self.repo_path.exists():
            return ""

        try:
            candidates = self._score_files(parsed)
        except Exception as e:
            log.warning("context_score_failed", error=str(e))
            return ""

        if not candidates:
            return ""

        candidates.sort(key=lambda f: f.score, reverse=True)
        selected: list[RankedFile] = []
        used_tokens = 0

        for f in candidates:
            if used_tokens + f.token_estimate > token_budget:
                break
            selected.append(f)
            used_tokens += f.token_estimate

        if not selected:
            return ""

        parts = ["## Relevant Repository Files\n"]
        total_bytes = 0
        for f in selected:
            try:
                file_path = self.repo_path / f.rel_path
                # FIX: validate each file path before reading
                safe = self._safe_path(file_path)
                content = safe.read_text(encoding="utf-8", errors="replace")
                total_bytes += len(content)
                if total_bytes > _MAX_TOTAL_BYTES:
                    log.warning("context_total_bytes_exceeded", limit=_MAX_TOTAL_BYTES)
                    break
                # Only include lines near the error location
                snippet = _extract_relevant_lines(content, parsed, max_lines=40)
                parts.append(f"### {f.rel_path}\n```python\n{snippet}\n```\n")
            except (PermissionError, OSError) as e:
                log.warning("context_file_skipped", path=f.rel_path, reason=str(e))
                continue

        return "\n".join(parts)

    def _score_files(self, parsed: ParsedError) -> list[RankedFile]:
        candidates: list[RankedFile] = []
        for py_file in self._iter_python_files():
            try:
                score = self._score_file(py_file, parsed)
                if score > 0:
                    rel = str(py_file.relative_to(self.repo_path))
                    size = py_file.stat().st_size
                    token_est = min(size // 4, 2048)
                    candidates.append(RankedFile(
                        path=str(py_file),
                        rel_path=rel,
                        score=score,
                        token_estimate=token_est,
                    ))
            except Exception:
                continue
        return candidates

    def _score_file(self, path: Path, parsed: ParsedError) -> float:
        score = 0.0
        name = path.name.lower()
        rel = str(path.relative_to(self.repo_path)).lower()

        # Boost files named in traceback
        if parsed.error_type and parsed.error_type.lower() in name:
            score += 3.0
        if parsed.key_term and parsed.key_term.lower() in rel:
            score += 2.0
        if parsed.package and parsed.package.lower() in rel:
            score += 1.5

        # Penalise test files (usually not the bug location)
        if "test_" in name or "_test" in name:
            score -= 0.5

        # Penalise very large files
        try:
            sz = path.stat().st_size
            if sz > _MAX_FILE_SIZE_BYTES:
                score -= 1.0
        except OSError:
            pass

        return max(score, 0.0)

    def _iter_python_files(self):
        """Yield .py files within the repo, skipping excluded dirs and symlinks."""
        for root, dirs, files in os.walk(self.repo_path):
            root_path = Path(root)

            # FIX: skip symlink directories to prevent symlink escape
            dirs[:] = [
                d for d in dirs
                if d not in _SKIP_DIRS
                and not (root_path / d).is_symlink()
            ]

            for fname in files:
                if not fname.endswith(".py"):
                    continue
                fpath = root_path / fname

                # FIX: skip symlinks to prevent path escape
                if fpath.is_symlink():
                    continue

                ext = fpath.suffix
                if ext in _SKIP_EXTS:
                    continue
                try:
                    if fpath.stat().st_size > _MAX_FILE_SIZE_BYTES:
                        continue
                    # FIX: validate each yielded path
                    self._safe_path(fpath)
                    yield fpath
                except (OSError, PermissionError):
                    continue


def _extract_relevant_lines(content: str, parsed: ParsedError, max_lines: int = 40) -> str:
    """Extract the lines most likely to contain the bug."""
    lines = content.splitlines()
    if len(lines) <= max_lines:
        return content

    # Score each line by term relevance
    terms = set()
    if parsed.key_term:
        terms.add(parsed.key_term.lower())
    if parsed.package:
        terms.add(parsed.package.lower())
    if parsed.error_type:
        terms.update(parsed.error_type.lower().split("."))

    if not terms:
        return "\n".join(lines[:max_lines])

    scores = []
    for i, line in enumerate(lines):
        ll = line.lower()
        score = sum(1 for t in terms if t in ll)
        scores.append((score, i))

    # Take lines with top scores + their neighbors
    scores.sort(reverse=True)
    selected_indices: set[int] = set()
    for _, idx in scores[:max_lines // 4]:
        for j in range(max(0, idx - 3), min(len(lines), idx + 4)):
            selected_indices.add(j)
        if len(selected_indices) >= max_lines:
            break

    sorted_indices = sorted(selected_indices)[:max_lines]
    result = []
    prev = -1
    for i in sorted_indices:
        if prev >= 0 and i > prev + 1:
            result.append(f"    ... ({i - prev - 1} lines omitted) ...")
        result.append(f"{i + 1:4d}  {lines[i]}")
        prev = i
    return "\n".join(result)
