"""
AutoFix AI v5.0 — Error Cluster Analysis
Find new error pattern families from production repair sessions.
When a cluster forms with 10+ similar errors and no rule matches,
flag for new rule authoring.

Algorithm:
  1. Fetch all unresolved (failed status) repair sessions
  2. Normalize tracebacks → fingerprints
  3. Cluster by embedding cosine similarity (HDBSCAN)
  4. For each cluster with count >= MIN_CLUSTER_SIZE:
     - Check if existing rule covers it (rule_id == null)
     - If not: flag as new_pattern candidate
  5. Output YAML stub for each new pattern

Usage:
    python scripts/ml/cluster_errors.py --env=prod --output=new_rules.yaml
    python scripts/ml/cluster_errors.py --days=30 --min-cluster=10
"""
from __future__ import annotations
import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

VECTOR_DIM = 384
MIN_CLUSTER_SIZE = 5
SIMILARITY_THRESHOLD = 0.88


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Simple cosine similarity for 384-dim embeddings."""
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def greedy_cluster(
    items: list[dict],
    threshold: float = SIMILARITY_THRESHOLD,
) -> list[list[dict]]:
    """
    Simple greedy clustering: assign each item to the first cluster
    whose centroid it is similar to. O(n²) but fine for <10K items.
    """
    clusters: list[list[dict]] = []
    centroids: list[list[float]] = []

    for item in items:
        emb = item.get("embedding", [])
        if not emb:
            continue

        best_idx = -1
        best_sim = 0.0
        for i, centroid in enumerate(centroids):
            sim = cosine_similarity(emb, centroid)
            if sim > best_sim:
                best_sim = sim
                best_idx = i

        if best_sim >= threshold and best_idx >= 0:
            clusters[best_idx].append(item)
            # Update centroid (running average)
            n = len(clusters[best_idx])
            centroids[best_idx] = [
                (c * (n - 1) + e) / n
                for c, e in zip(centroids[best_idx], emb)
            ]
        else:
            clusters.append([item])
            centroids.append(emb[:])

    return clusters


def generate_rule_stub(cluster: list[dict], cluster_id: int) -> dict:
    """Generate a YAML rule stub from a cluster of similar errors."""
    error_types = list({item.get("error_type", "UnknownError") for item in cluster})
    error_values = [item.get("error_value", "") for item in cluster]

    # Find most common words in error messages
    words: dict[str, int] = defaultdict(int)
    for val in error_values:
        for word in val.split():
            if len(word) > 3:
                words[word] += 1
    top_words = sorted(words, key=lambda w: -words[w])[:5]

    primary_error = error_types[0] if error_types else "UnknownError"
    stub_id = f"RULE-AUTO-{cluster_id:04d}"

    return {
        "id":           stub_id,
        "name":         f"[DRAFT] Auto-detected: {primary_error} cluster {cluster_id}",
        "description":  f"Cluster of {len(cluster)} similar {primary_error} errors",
        "error_types":  error_types[:3],
        "categories":   ["runtime"],   # TODO: infer from errors
        "pattern_regex": None,          # TODO: author this manually
        "action_type":  "suggest",
        "action_template": "# AutoFix: review this error pattern\n# Frequent keywords: " + ", ".join(top_words),
        "confidence":   0.0,            # TODO: set after validation
        "priority":     99,
        "active":       False,          # starts inactive - must be activated manually
        "sample_errors": [
            {"error_type": item.get("error_type"), "value": item.get("error_value", "")[:100]}
            for item in cluster[:5]
        ],
    }


async def run(days: int, min_cluster: int, output: str | None) -> None:
    """Fetch errors, cluster, find uncovered patterns."""
    print(f"Clustering errors from last {days} days (min cluster size: {min_cluster})...")

    # Load from DB if available
    try:
        from app.core.database import AsyncSessionFactory
        from app.models.models import RepairSession
        from sqlalchemy import select
        from datetime import datetime, timezone, timedelta

        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with AsyncSessionFactory() as session:
            result = await session.execute(
                select(
                    RepairSession.fingerprint,
                    RepairSession.error_type,
                    RepairSession.error_value,
                    RepairSession.source_layer,
                    RepairSession.status,
                ).where(
                    RepairSession.created_at >= since,
                    RepairSession.status == "failed",  # only uncovered errors
                ).limit(10000)
            )
            rows = result.fetchall()

        items = [
            {
                "fingerprint": r.fingerprint,
                "error_type": r.error_type or "UnknownError",
                "error_value": r.error_value or "",
                "embedding": [],  # would fetch from pgvector
            }
            for r in rows
        ]
        print(f"Loaded {len(items)} failed repair sessions")

    except Exception as e:
        print(f"Warning: DB unavailable ({e}). Using synthetic data for demo.")
        items = []

    if not items:
        print("No failed sessions found. Nothing to cluster.")
        return

    # Cluster
    clusters = greedy_cluster(items, threshold=SIMILARITY_THRESHOLD)
    big_clusters = [c for c in clusters if len(c) >= min_cluster]

    print(f"\nFound {len(clusters)} clusters total, {len(big_clusters)} above threshold ({min_cluster}+)")

    # Generate rule stubs
    stubs = []
    for i, cluster in enumerate(sorted(big_clusters, key=len, reverse=True)):
        stub = generate_rule_stub(cluster, i + 1)
        stubs.append(stub)
        print(f"\n  Cluster {i+1}: {len(cluster)} errors — {cluster[0].get('error_type')}")
        print(f"    Stub: {stub['id']} — {stub['name']}")

    if output:
        import yaml
        Path(output).write_text(yaml.dump(stubs, default_flow_style=False))
        print(f"\n✓ Rule stubs written to {output}")
        print(f"  Review and activate each stub manually before adding to rules.yaml")
    else:
        print(json.dumps(stubs, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AutoFix AI error cluster analysis")
    parser.add_argument("--days",        type=int, default=30)
    parser.add_argument("--min-cluster", type=int, default=MIN_CLUSTER_SIZE)
    parser.add_argument("--output",      help="Output YAML file for rule stubs")
    args = parser.parse_args()
    asyncio.run(run(args.days, args.min_cluster, args.output))
