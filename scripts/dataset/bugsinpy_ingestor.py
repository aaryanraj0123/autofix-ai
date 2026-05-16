"""
AutoFix AI v5.0 — BugsInPy Dataset Ingestion
Parses the BugsInPy benchmark (493 bugs, 17 Python projects) into
AutoFix memory entries + fine-tuning training samples.

Repository: https://github.com/soarsmu/BugsInPy
Setup:
    git clone https://github.com/soarsmu/BugsInPy /tmp/BugsInPy
    python scripts/dataset/bugsinpy_ingestor.py --repo /tmp/BugsInPy --output data/bugsinpy.jsonl

BugsInPy bug structure:
    bug.info          -> metadata (error type, description)
    bug_patch.py      -> the fix (unified diff)
    test_cases.py     -> failing test
"""
from __future__ import annotations
import argparse
import asyncio
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import structlog

log = structlog.get_logger(__name__)

# 17 projects in BugsInPy with their known error categories
PROJECT_CATEGORIES = {
    "ansible":    "runtime",
    "black":      "syntax",
    "cookiecutter": "dependency",
    "fastapi":    "type_error",
    "httpie":     "network",
    "keras":      "type_error",
    "luigi":      "runtime",
    "matplotlib": "attribute_error",
    "pandas":     "attribute_error",
    "poetry":     "dependency",
    "pvlib":      "value_error",
    "PySimpleGUI": "attribute_error",
    "pytest":     "runtime",
    "scikit-learn": "type_error",
    "scrapy":     "network",
    "spacy":      "import_error",
    "thefuck":    "runtime",
    "tornado":    "async",
    "tqdm":       "runtime",
    "youtube-dl": "network",
}

SYSTEM_PROMPT = """You are AutoFix AI. Given a Python bug, output a minimal repair JSON:
{"patch": "unified diff or code fix", "explanation": "one sentence", "confidence": 0.9}
Output JSON only."""


@dataclass
class BugEntry:
    project: str
    bug_id: int
    description: str
    error_type: str
    error_category: str
    traceback: str
    patch: str
    test_case: str
    python_version: str = "3.x"
    tags: list[str] = field(default_factory=list)


class BugsInPyIngestor:
    """
    Reads the BugsInPy directory structure and produces:
    1. ShareGPT JSONL for fine-tuning
    2. Memory entries for the Second Brain
    3. Evaluation harness inputs
    """

    def __init__(self, repo_path: str):
        self.repo = Path(repo_path)
        self._verify()

    def _verify(self):
        if not (self.repo / "projects").exists():
            raise FileNotFoundError(
                f"BugsInPy repo not found at {self.repo}.\n"
                f"Clone it: git clone https://github.com/soarsmu/BugsInPy {self.repo}"
            )

    def iter_bugs(self) -> Iterator[BugEntry]:
        """Iterate all bugs in the repository."""
        projects_dir = self.repo / "projects"
        for project_dir in sorted(projects_dir.iterdir()):
            if not project_dir.is_dir():
                continue
            project = project_dir.name
            bugs_dir = project_dir / "bugs"
            if not bugs_dir.exists():
                continue

            for bug_dir in sorted(bugs_dir.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 0):
                if not bug_dir.is_dir():
                    continue
                try:
                    bug = self._parse_bug(project, bug_dir)
                    if bug:
                        yield bug
                except Exception as e:
                    log.warning("bug_parse_failed", project=project, bug=bug_dir.name, error=str(e))

    def _parse_bug(self, project: str, bug_dir: Path) -> BugEntry | None:
        bug_id = int(bug_dir.name) if bug_dir.name.isdigit() else 0

        # Read bug info
        info_file = bug_dir / "bug.info"
        patch_file = bug_dir / "bug_patch.py"
        test_file  = bug_dir / "test_cases.py"

        if not (info_file.exists() and patch_file.exists()):
            return None

        info = self._parse_info(info_file)
        patch = patch_file.read_text(errors="replace")
        test  = test_file.read_text(errors="replace") if test_file.exists() else ""

        # Extract error info from info
        error_type = info.get("error_type", "RuntimeError")
        error_msg  = info.get("error_message", "")
        traceback  = info.get("traceback", self._synthesize_traceback(project, error_type, error_msg))

        return BugEntry(
            project=project,
            bug_id=bug_id,
            description=info.get("description", f"Bug {bug_id} in {project}"),
            error_type=error_type,
            error_category=PROJECT_CATEGORIES.get(project, "runtime"),
            traceback=traceback,
            patch=patch[:3000],
            test_case=test[:1000],
            python_version=info.get("python_version", "3.x"),
            tags=[project, error_type, PROJECT_CATEGORIES.get(project, "runtime")],
        )

    def _parse_info(self, info_file: Path) -> dict:
        """Parse bug.info format: key=value pairs."""
        info: dict = {}
        try:
            for line in info_file.read_text().splitlines():
                if "=" in line:
                    k, _, v = line.partition("=")
                    info[k.strip()] = v.strip()
        except Exception:
            pass
        return info

    def _synthesize_traceback(self, project: str, error_type: str, error_msg: str) -> str:
        """Synthesize a minimal traceback from available info."""
        return (
            f"Traceback (most recent call last):\n"
            f"  File \"{project}/main.py\", line 1, in <module>\n"
            f"{error_type}: {error_msg or f'Error in {project}'}"
        )

    def to_training_samples(self, bugs: list[BugEntry]) -> list[dict]:
        """Convert bug entries to ShareGPT training samples."""
        samples = []
        for bug in bugs:
            if not bug.patch or len(bug.patch) < 20:
                continue
            samples.append({
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": (
                        f"## Project: {bug.project} Bug #{bug.bug_id}\n\n"
                        f"## Description\n{bug.description}\n\n"
                        f"## Error Type\n{bug.error_type}\n\n"
                        f"## Traceback\n```\n{bug.traceback[:1500]}\n```\n\n"
                        f"## Failing Test\n```python\n{bug.test_case[:500]}\n```\n\n"
                        "Generate the minimal repair JSON."
                    )},
                    {"role": "assistant", "content": json.dumps({
                        "patch": bug.patch[:1000],
                        "explanation": f"Fixed {bug.error_type} in {bug.project}",
                        "confidence": 0.92,
                    })},
                ],
                "metadata": {
                    "project": bug.project,
                    "bug_id": bug.bug_id,
                    "error_type": bug.error_type,
                    "source": "bugsinpy",
                },
            })
        return samples

    def to_memory_entries(self, bugs: list[BugEntry]) -> list[dict]:
        """Convert bug entries to Second Brain memory entry format."""
        entries = []
        for bug in bugs:
            if not bug.patch:
                continue
            entries.append({
                "error_type": bug.error_type,
                "error_category": bug.error_category,
                "error_message_template": bug.description[:200],
                "fix_code": bug.patch[:2000],
                "fix_description": f"BugsInPy #{bug.bug_id}: {bug.description[:100]}",
                "fix_type": "patch",
                "source_layer": "seed",
                "confidence": 0.85,
                "packages": [bug.project],
                "python_versions": [bug.python_version],
                "source_dataset": "bugsinpy",
            })
        return entries

    def to_eval_inputs(self, bugs: list[BugEntry]) -> list[dict]:
        """Format for SWE-bench-style evaluation."""
        return [
            {
                "instance_id": f"bugsinpy__{bug.project}__{bug.bug_id}",
                "problem_statement": bug.description,
                "traceback": bug.traceback,
                "patch": bug.patch,
                "test_case": bug.test_case,
                "project": bug.project,
                "error_type": bug.error_type,
                "category": bug.error_category,
            }
            for bug in bugs
        ]


def run(repo_path: str, output_dir: str, limit: int | None = None) -> None:
    """Main ingestion pipeline."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    ingestor = BugsInPyIngestor(repo_path)
    bugs = list(ingestor.iter_bugs())
    if limit:
        bugs = bugs[:limit]

    log.info("bugs_loaded", count=len(bugs),
             projects=len(set(b.project for b in bugs)))

    # Training data
    training = ingestor.to_training_samples(bugs)
    train_path = output / "bugsinpy_training.jsonl"
    with open(train_path, "w") as f:
        for s in training:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    log.info("training_written", path=str(train_path), samples=len(training))

    # Memory entries
    memory = ingestor.to_memory_entries(bugs)
    mem_path = output / "bugsinpy_memory.jsonl"
    with open(mem_path, "w") as f:
        for m in memory:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    log.info("memory_written", path=str(mem_path), entries=len(memory))

    # Evaluation inputs
    evals = ingestor.to_eval_inputs(bugs)
    eval_path = output / "bugsinpy_eval.jsonl"
    with open(eval_path, "w") as f:
        for e in evals:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    log.info("eval_written", path=str(eval_path), instances=len(evals))

    # Stats
    by_project = {}
    by_category = {}
    for bug in bugs:
        by_project[bug.project] = by_project.get(bug.project, 0) + 1
        by_category[bug.error_category] = by_category.get(bug.error_category, 0) + 1

    print(f"\n✓ BugsInPy ingestion complete:")
    print(f"  {len(bugs)} bugs across {len(by_project)} projects")
    print(f"  {len(training)} training samples → {train_path.name}")
    print(f"  {len(memory)} memory entries → {mem_path.name}")
    print(f"  {len(evals)} eval instances → {eval_path.name}")
    print(f"\n  By category: {dict(sorted(by_category.items(), key=lambda x: -x[1]))}")
    print(f"\n  Largest projects: {dict(list(sorted(by_project.items(), key=lambda x: -x[1]))[:5])}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BugsInPy ingestion")
    parser.add_argument("--repo", default="/tmp/BugsInPy", help="Path to BugsInPy clone")
    parser.add_argument("--output", default="data/bugsinpy", help="Output directory")
    parser.add_argument("--limit", type=int, help="Max bugs to process")
    args = parser.parse_args()
    run(args.repo, args.output, args.limit)
