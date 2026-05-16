"""
AutoFix AI v5.0 — A/B Testing Framework
Compare rule engine vs vector cache vs LLM on the same error stream.

Usage:
    python scripts/ml/abtest.py --experiment=rule_vs_llm --days=7
"""
from __future__ import annotations
import argparse, asyncio, json, sys, hashlib
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))


def assign_variant(org_id: str, fingerprint: str, experiment: str) -> str:
    """Deterministic variant assignment via hash (no randomness, reproducible)."""
    key = f"{experiment}:{org_id}:{fingerprint}"
    h = int(hashlib.md5(key.encode()).hexdigest(), 16)
    return "control" if h % 2 == 0 else "treatment"


async def run_experiment(experiment: str, days: int, output: str | None) -> None:
    """
    Compare outcomes between control (rule/cache) and treatment (LLM).
    Metrics: fix_rate, cost, latency, revert_rate.
    """
    print(f"A/B experiment: {experiment} | window: {days} days")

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
                    RepairSession.status,
                    RepairSession.source_layer,
                    RepairSession.total_elapsed_ms,
                    RepairSession.llm_cost_usd,
                    RepairSession.org_id,
                ).where(RepairSession.created_at >= since)
                .limit(50000)
            )
            rows = result.fetchall()
    except Exception as e:
        print(f"DB unavailable: {e}")
        rows = []

    results: dict[str, dict] = {
        "control":   {"total": 0, "fixed": 0, "cost": 0.0, "latency": []},
        "treatment": {"total": 0, "fixed": 0, "cost": 0.0, "latency": []},
    }

    for r in rows:
        variant = assign_variant(str(r.org_id), r.fingerprint or "", experiment)
        d = results[variant]
        d["total"] += 1
        if r.status == "fixed":
            d["fixed"] += 1
        d["cost"] += float(r.llm_cost_usd or 0)
        if r.total_elapsed_ms:
            d["latency"].append(r.total_elapsed_ms)

    def summarize(d: dict) -> dict:
        lats = sorted(d["latency"])
        n = len(lats)
        return {
            "total":    d["total"],
            "fixed":    d["fixed"],
            "fix_rate": round(d["fixed"] / d["total"], 4) if d["total"] else None,
            "cost_usd": round(d["cost"], 4),
            "p50_ms":   lats[n // 2] if lats else None,
            "p95_ms":   lats[int(n * 0.95)] if lats else None,
        }

    report = {
        "experiment": experiment,
        "days": days,
        "control":   summarize(results["control"]),
        "treatment": summarize(results["treatment"]),
    }

    print(json.dumps(report, indent=2))
    if output:
        Path(output).write_text(json.dumps(report, indent=2))
        print(f"\n✓ Results written to {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--experiment", default="rule_vs_llm")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--output")
    args = parser.parse_args()
    asyncio.run(run_experiment(args.experiment, args.days, args.output))
