"""
AutoFix AI v5.0 — Billing Engine
Usage metering, plan limit enforcement, overage billing, trial periods.

Middleware flow per request to POST /api/v1/repairs:
  1. Identify org from JWT/API key
  2. Check plan limits (repairs_per_month)
  3. Check trial status (14-day free trial)
  4. Increment usage counter atomically in Redis
  5. If over limit → 402 Payment Required with upgrade URL
  6. On repair completion → record billable event to ClickHouse

Plans:
  free       → 50 repairs/month, $0
  indie      → 500 repairs/month, $19/month
  team       → 5,000 repairs/month, $29/seat/month
  enterprise → unlimited, $59/seat/month, $50K floor
"""
from __future__ import annotations
import json
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any

import structlog
from fastapi import HTTPException, Request, status

log = structlog.get_logger(__name__)

# Plan definitions
PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "repairs_per_month": 50,
        "llm_budget_usd": 0.0,
        "price_monthly": 0,
        "trial_days": 0,
        "features": ["rule_engine", "cache"],
    },
    "indie": {
        "repairs_per_month": 500,
        "llm_budget_usd": 10.0,
        "price_monthly": 19,
        "trial_days": 14,
        "features": ["rule_engine", "cache", "vector", "local_llm"],
    },
    "team": {
        "repairs_per_month": 5000,
        "llm_budget_usd": 50.0,
        "price_monthly": 29,  # per seat
        "trial_days": 14,
        "features": ["rule_engine", "cache", "vector", "local_llm", "anthropic_llm"],
    },
    "enterprise": {
        "repairs_per_month": 999_999,
        "llm_budget_usd": 500.0,
        "price_monthly": 59,  # per seat
        "trial_days": 30,
        "features": ["rule_engine", "cache", "vector", "local_llm", "anthropic_llm", "sso", "audit"],
    },
}

# Overage pricing (per repair above plan limit)
OVERAGE_PRICE_PER_REPAIR = 0.10  # $0.10 per repair over limit


class UsageMeter:
    """
    Atomic usage counting via Redis.
    Key pattern: usage:{org_id}:{YYYY-MM}
    TTL: 35 days (auto-expires old months)
    """

    def __init__(self, redis):
        self._redis = redis

    def _key(self, org_id: str) -> str:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        return f"usage:{org_id}:{month}"

    async def get_count(self, org_id: str) -> int:
        """Get current month repair count for org."""
        try:
            val = await self._redis.get(self._key(org_id))
            return int(val) if val else 0
        except Exception as e:
            log.warning("usage_get_failed", org_id=org_id, error=str(e))
            return 0

    async def increment(self, org_id: str) -> int:
        """Atomically increment and return new count."""
        try:
            key = self._key(org_id)
            count = await self._redis.incr(key)
            # Set TTL on first write
            if count == 1:
                await self._redis.expire(key, 60 * 60 * 24 * 35)  # 35 days
            return count
        except Exception as e:
            log.error("usage_increment_failed", org_id=org_id, error=str(e))
            return 0

    async def get_monthly_summary(self, org_id: str) -> dict:
        """Get usage summary for billing dashboard."""
        count = await self.get_count(org_id)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        return {
            "org_id": org_id,
            "month": month,
            "repairs_used": count,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    async def reset(self, org_id: str) -> None:
        """Reset usage counter (admin: new billing period)."""
        await self._redis.delete(self._key(org_id))
        log.info("usage_reset", org_id=org_id)


class TrialManager:
    """Manages 14-day free trial for indie/team/enterprise plans."""

    @staticmethod
    def is_in_trial(org_created_at: datetime, plan: str) -> bool:
        trial_days = PLANS.get(plan, {}).get("trial_days", 0)
        if trial_days == 0:
            return False
        now = datetime.now(timezone.utc)
        if org_created_at.tzinfo is None:
            org_created_at = org_created_at.replace(tzinfo=timezone.utc)
        return (now - org_created_at).days < trial_days

    @staticmethod
    def trial_days_remaining(org_created_at: datetime, plan: str) -> int:
        trial_days = PLANS.get(plan, {}).get("trial_days", 0)
        if trial_days == 0:
            return 0
        now = datetime.now(timezone.utc)
        if org_created_at.tzinfo is None:
            org_created_at = org_created_at.replace(tzinfo=timezone.utc)
        elapsed = (now - org_created_at).days
        return max(0, trial_days - elapsed)


class BillingEnforcer:
    """
    Enforces plan limits on repair requests.
    Called as a FastAPI dependency or middleware.
    """

    def __init__(self, meter: UsageMeter):
        self._meter = meter

    async def check_and_increment(
        self,
        org_id: str,
        plan: str,
        org_created_at: datetime,
        repairs_per_month: int,
    ) -> dict:
        """
        Check if org is within limits.
        Returns usage dict. Raises HTTPException 402 if over limit.
        """
        # Count BEFORE incrementing (preview check)
        current = await self._meter.get_count(org_id)
        limit = repairs_per_month

        # Trial period: double the limit
        in_trial = TrialManager.is_in_trial(org_created_at, plan)
        if in_trial:
            limit = limit * 2

        if current >= limit and plan == "free":
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "error": "plan_limit_exceeded",
                    "message": f"Free plan limit of {limit} repairs/month reached.",
                    "repairs_used": current,
                    "repairs_limit": limit,
                    "upgrade_url": "https://app.autofix.ai/billing",
                    "plans": {
                        "indie": "$19/month — 500 repairs",
                        "team": "$29/seat/month — 5,000 repairs",
                    },
                },
            )

        # Paid plans: track overage but allow (charge separately)
        new_count = await self._meter.increment(org_id)
        is_overage = new_count > limit and plan != "enterprise"

        return {
            "org_id": org_id,
            "plan": plan,
            "repairs_used": new_count,
            "repairs_limit": limit,
            "in_trial": in_trial,
            "trial_days_remaining": TrialManager.trial_days_remaining(org_created_at, plan),
            "is_overage": is_overage,
            "overage_count": max(0, new_count - limit),
            "overage_charge_usd": max(0, new_count - limit) * OVERAGE_PRICE_PER_REPAIR,
        }


class OverageTracker:
    """
    Tracks overage repairs for end-of-month billing.
    Writes to Redis sorted set for efficient range queries.
    """

    def __init__(self, redis):
        self._redis = redis

    async def record_overage(self, org_id: str, session_id: str) -> None:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        key = f"overage:{org_id}:{month}"
        score = time.time()
        await self._redis.zadd(key, {session_id: score})
        await self._redis.expire(key, 60 * 60 * 24 * 35)

    async def get_overage_count(self, org_id: str) -> int:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        key = f"overage:{org_id}:{month}"
        try:
            return await self._redis.zcard(key) or 0
        except Exception:
            return 0

    async def calculate_overage_invoice(self, org_id: str, plan: str) -> dict:
        count = await self.get_overage_count(org_id)
        amount_usd = count * OVERAGE_PRICE_PER_REPAIR
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        return {
            "org_id": org_id,
            "month": month,
            "plan": plan,
            "overage_repairs": count,
            "unit_price_usd": OVERAGE_PRICE_PER_REPAIR,
            "total_usd": amount_usd,
            "stripe_description": f"AutoFix AI overage — {count} repairs @ $0.10 ({month})",
        }


class InvoiceGenerator:
    """
    Generates invoice data for Stripe or PDF generation.
    Called at end of billing period.
    """

    def __init__(self, meter: UsageMeter, overage: OverageTracker):
        self._meter = meter
        self._overage = overage

    async def generate(self, org_id: str, plan: str, seats: int = 1) -> dict:
        usage = await self._meter.get_monthly_summary(org_id)
        overage = await self._overage.calculate_overage_invoice(org_id, plan)
        plan_data = PLANS.get(plan, PLANS["free"])
        month = datetime.now(timezone.utc).strftime("%Y-%m")

        base_amount = plan_data["price_monthly"] * seats
        total_amount = base_amount + overage["total_usd"]

        return {
            "invoice_id": str(uuid.uuid4()),
            "org_id": org_id,
            "period": month,
            "line_items": [
                {
                    "description": f"AutoFix AI {plan.title()} × {seats} seats",
                    "quantity": seats,
                    "unit_price": plan_data["price_monthly"],
                    "amount": base_amount,
                },
                *(
                    [{
                        "description": f"Overage — {overage['overage_repairs']} repairs",
                        "quantity": overage["overage_repairs"],
                        "unit_price": OVERAGE_PRICE_PER_REPAIR,
                        "amount": overage["total_usd"],
                    }]
                    if overage["overage_repairs"] > 0 else []
                ),
            ],
            "subtotal": total_amount,
            "tax": round(total_amount * 0.0, 2),  # tax handled by Stripe Tax
            "total": total_amount,
            "currency": "usd",
            "repairs_used": usage["repairs_used"],
            "repairs_limit": plan_data["repairs_per_month"] * seats,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
