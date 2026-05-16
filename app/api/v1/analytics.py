"""
AutoFix AI v5.0 — Analytics API
GET /api/v1/analytics — repair trends, cost breakdown, tier distribution, cache efficiency.
All aggregations done in PostgreSQL via async SQLAlchemy (ClickHouse when >10M events).
"""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select, case, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.dependencies import get_current_user, CurrentUser
from app.models.models import RepairSession

router = APIRouter()


@router.get("")
async def get_analytics(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    days: int = Query(30, ge=1, le=365, description="Lookback window in days"),
) -> dict:
    """
    Comprehensive analytics for the authenticated org.
    Returns: summary, trends (daily), tier_distribution, top_errors, cost_breakdown, cache_efficiency.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    org_id = current_user.org_id

    base_q = select(RepairSession).where(
        RepairSession.org_id == org_id,
        RepairSession.created_at >= since,
    )

    # ── Summary stats ──────────────────────────────────────────────────────────
    summary_q = select(
        func.count(RepairSession.id).label("total"),
        func.sum(case((RepairSession.status == "fixed", 1), else_=0)).label("fixed"),
        func.sum(case((RepairSession.status == "failed", 1), else_=0)).label("failed"),
        func.avg(RepairSession.total_elapsed_ms).label("avg_elapsed_ms"),
        func.sum(RepairSession.llm_cost_usd).label("total_cost_usd"),
        func.avg(RepairSession.llm_cost_usd).label("avg_cost_usd"),
    ).where(
        RepairSession.org_id == org_id,
        RepairSession.created_at >= since,
    )
    summary_result = await db.execute(summary_q)
    summary_row = summary_result.one()
    total = summary_row.total or 0
    fixed = summary_row.fixed or 0

    # ── Daily trend (repairs + fix rate per day) ───────────────────────────────
    daily_q = await db.execute(
        select(
            func.date_trunc("day", RepairSession.created_at).label("day"),
            func.count(RepairSession.id).label("repairs"),
            func.sum(case((RepairSession.status == "fixed", 1), else_=0)).label("fixed"),
            func.sum(RepairSession.llm_cost_usd).label("cost_usd"),
        ).where(
            RepairSession.org_id == org_id,
            RepairSession.created_at >= since,
        ).group_by(text("day")).order_by(text("day"))
    )
    daily_rows = daily_q.fetchall()

    # ── Tier distribution ──────────────────────────────────────────────────────
    tier_q = await db.execute(
        select(
            RepairSession.source_layer,
            func.count(RepairSession.id).label("count"),
            func.avg(RepairSession.total_elapsed_ms).label("avg_ms"),
            func.sum(RepairSession.llm_cost_usd).label("cost_usd"),
            func.avg(case((RepairSession.status == "fixed", 1.0), else_=0.0)).label("fix_rate"),
        ).where(
            RepairSession.org_id == org_id,
            RepairSession.created_at >= since,
            RepairSession.source_layer.isnot(None),
        ).group_by(RepairSession.source_layer)
    )
    tier_rows = tier_q.fetchall()

    # ── Top error types ────────────────────────────────────────────────────────
    error_q = await db.execute(
        select(
            RepairSession.error_type,
            func.count(RepairSession.id).label("count"),
            func.sum(case((RepairSession.status == "fixed", 1), else_=0)).label("fixed"),
        ).where(
            RepairSession.org_id == org_id,
            RepairSession.created_at >= since,
        ).group_by(RepairSession.error_type)
        .order_by(func.count(RepairSession.id).desc())
        .limit(10)
    )
    error_rows = error_q.fetchall()

    # ── Latency distribution (P50/P95/P99) ────────────────────────────────────
    latency_q = await db.execute(
        select(
            func.percentile_cont(0.50).within_group(
                RepairSession.total_elapsed_ms
            ).label("p50"),
            func.percentile_cont(0.95).within_group(
                RepairSession.total_elapsed_ms
            ).label("p95"),
            func.percentile_cont(0.99).within_group(
                RepairSession.total_elapsed_ms
            ).label("p99"),
        ).where(
            RepairSession.org_id == org_id,
            RepairSession.created_at >= since,
            RepairSession.total_elapsed_ms.isnot(None),
        )
    )
    latency_row = latency_q.one_or_none()

    # ── Cost breakdown by model ────────────────────────────────────────────────
    # Free tiers ($0): rule, l1_cache, vector_cache, autoformat
    free_layers = ["rule", "l1_cache", "vector_cache", "autoformat"]
    paid_layers = ["local_llm", "anthropic_llm"]

    cost_q = await db.execute(
        select(
            RepairSession.source_layer,
            func.sum(RepairSession.llm_cost_usd).label("cost_usd"),
            func.count(RepairSession.id).label("repairs"),
        ).where(
            RepairSession.org_id == org_id,
            RepairSession.created_at >= since,
        ).group_by(RepairSession.source_layer)
    )
    cost_rows = cost_q.fetchall()

    # ── Assemble response ──────────────────────────────────────────────────────
    tier_data = {}
    for row in tier_rows:
        layer = row.source_layer or "unknown"
        tier_data[layer] = {
            "count": row.count,
            "avg_elapsed_ms": float(row.avg_ms or 0),
            "cost_usd": float(row.cost_usd or 0),
            "fix_rate": float(row.fix_rate or 0),
            "is_free": layer in free_layers,
        }

    # Cache efficiency = (rule + l1_cache + vector_cache) / total
    free_hits = sum(tier_data.get(l, {}).get("count", 0) for l in free_layers)
    cache_hit_rate = free_hits / total if total > 0 else 0.0
    zero_cost_rate = sum(
        1 for r in (tier_rows) if (r.source_layer or "") in free_layers
    ) / len(tier_rows) if tier_rows else 0.0

    return {
        "period_days": days,
        "since": since.isoformat(),
        "summary": {
            "total_repairs": total,
            "fixed": fixed,
            "failed": int(summary_row.failed or 0),
            "fix_rate": round(fixed / total, 4) if total > 0 else 0.0,
            "avg_elapsed_ms": round(float(summary_row.avg_elapsed_ms or 0), 1),
            "total_cost_usd": round(float(summary_row.total_cost_usd or 0), 6),
            "avg_cost_per_repair_usd": round(float(summary_row.avg_cost_usd or 0), 6),
            "free_repair_rate": round(cache_hit_rate, 4),
            "estimated_savings_usd": round(
                free_hits * 0.006, 4
            ),  # vs all-Anthropic cost
        },
        "daily_trend": [
            {
                "date": row.day.strftime("%Y-%m-%d") if row.day else None,
                "repairs": row.repairs,
                "fixed": row.fixed or 0,
                "fix_rate": round((row.fixed or 0) / row.repairs, 4) if row.repairs > 0 else 0.0,
                "cost_usd": round(float(row.cost_usd or 0), 6),
            }
            for row in daily_rows
        ],
        "tier_distribution": {
            k: v for k, v in sorted(
                tier_data.items(), key=lambda x: -x[1]["count"]
            )
        },
        "top_errors": [
            {
                "error_type": row.error_type,
                "count": row.count,
                "fixed": row.fixed or 0,
                "fix_rate": round((row.fixed or 0) / row.count, 4) if row.count > 0 else 0.0,
            }
            for row in error_rows
        ],
        "latency_ms": {
            "p50": round(float(latency_row.p50 or 0), 1) if latency_row else 0,
            "p95": round(float(latency_row.p95 or 0), 1) if latency_row else 0,
            "p99": round(float(latency_row.p99 or 0), 1) if latency_row else 0,
        },
        "cost_breakdown": [
            {
                "layer": row.source_layer or "unknown",
                "repairs": row.repairs,
                "cost_usd": round(float(row.cost_usd or 0), 6),
                "is_free": (row.source_layer or "") in free_layers,
            }
            for row in cost_rows
        ],
        "cache_efficiency": {
            "free_tier_hit_rate": round(cache_hit_rate, 4),
            "free_tier_repairs": free_hits,
            "paid_tier_repairs": total - free_hits,
            "cost_vs_all_anthropic": {
                "actual_cost_usd": round(float(summary_row.total_cost_usd or 0), 4),
                "hypothetical_all_anthropic_usd": round(total * 0.006, 4),
                "savings_usd": round(total * 0.006 - float(summary_row.total_cost_usd or 0), 4),
                "savings_pct": round(
                    (1 - float(summary_row.total_cost_usd or 0) / (total * 0.006)) * 100, 1
                ) if total > 0 else 0.0,
            },
        },
    }


@router.get("/cost")
async def get_cost_breakdown(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    days: int = Query(30, ge=1, le=365),
) -> dict:
    """LLM cost breakdown by day and model."""
    since = datetime.now(timezone.utc) - timedelta(days=days)

    rows = await db.execute(
        select(
            func.date_trunc("day", RepairSession.created_at).label("day"),
            RepairSession.source_layer,
            func.count(RepairSession.id).label("repairs"),
            func.sum(RepairSession.llm_cost_usd).label("cost_usd"),
            func.sum(RepairSession.llm_input_tokens).label("input_tokens"),
            func.sum(RepairSession.llm_output_tokens).label("output_tokens"),
        ).where(
            RepairSession.org_id == current_user.org_id,
            RepairSession.created_at >= since,
        ).group_by(text("day"), RepairSession.source_layer)
        .order_by(text("day"), RepairSession.source_layer)
    )

    data = rows.fetchall()
    return {
        "period_days": days,
        "by_day_and_layer": [
            {
                "date": r.day.strftime("%Y-%m-%d") if r.day else None,
                "layer": r.source_layer or "unknown",
                "repairs": r.repairs,
                "cost_usd": round(float(r.cost_usd or 0), 6),
                "input_tokens": r.input_tokens or 0,
                "output_tokens": r.output_tokens or 0,
            }
            for r in data
        ],
    }


@router.get("/swe-bench")
async def get_swe_bench_accuracy(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """
    Internal accuracy metrics vs known bug patterns.
    Compares resolved vs expected for seed pattern fingerprints.
    """
    from seeds.seed_patterns import SEED_PATTERNS
    from app.services.fingerprinting import compute_fingerprint, ParsedError

    # Get fingerprints for all seed patterns
    seed_fps = []
    for p in SEED_PATTERNS:
        parsed = ParsedError(
            error_type=p["error_type"],
            error_value=p["error_message_template"],
            error_value_normalized=p["error_message_template"],
            module=None,
            package=p["packages"][0] if p.get("packages") else None,
            top_function=None,
            frames=[],
            error_category=p["error_category"],
            key_term=None,
        )
        seed_fps.append(compute_fingerprint(parsed))

    if not seed_fps:
        return {"accuracy": 0.0, "total": 0, "resolved": 0}

    # Count repairs matching these fingerprints
    q = await db.execute(
        select(
            RepairSession.fingerprint,
            RepairSession.status,
            func.count(RepairSession.id).label("count"),
        ).where(
            RepairSession.fingerprint.in_(seed_fps),
            RepairSession.org_id == current_user.org_id,
        ).group_by(RepairSession.fingerprint, RepairSession.status)
    )
    rows = q.fetchall()

    total = sum(r.count for r in rows)
    resolved = sum(r.count for r in rows if r.status == "fixed")

    return {
        "description": "Accuracy on AutoFix AI seed bug patterns",
        "seed_patterns": len(SEED_PATTERNS),
        "encountered_in_prod": len({r.fingerprint for r in rows}),
        "total_repairs": total,
        "resolved": resolved,
        "accuracy": round(resolved / total, 4) if total > 0 else None,
        "note": "NULL accuracy = no seed patterns seen in production yet",
    }
