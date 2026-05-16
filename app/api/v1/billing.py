"""
AutoFix AI v5.0 — Billing API (Stripe)
Pricing: $0 free / $19 indie / $29/seat team / $59/seat enterprise
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated
from app.core.config import settings
from app.core.database import get_db
from app.dependencies import get_current_user, CurrentUser
from app.models.models import Organization

router = APIRouter()

PLANS = {
    "free":       {"name": "Free",       "price_monthly": 0,    "repairs_per_month": 50,  "seats": 1},
    "indie":      {"name": "Indie",      "price_monthly": 19,   "repairs_per_month": 500, "seats": 1},
    "team":       {"name": "Team",       "price_monthly": 29,   "repairs_per_month": 5000,"seats": 5, "per_seat": True},
    "enterprise": {"name": "Enterprise", "price_monthly": 59,   "repairs_per_month": 99999,"seats": 50, "per_seat": True},
}

@router.get("/plans")
async def get_plans() -> dict:
    return {"plans": PLANS}

@router.post("/checkout")
async def create_checkout(
    body: dict,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Create Stripe checkout session."""
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(503, "Billing not configured")
    plan = body.get("plan", "indie")
    if plan not in PLANS:
        raise HTTPException(400, f"Unknown plan: {plan}")

    try:
        import stripe
        stripe.api_key = settings.STRIPE_SECRET_KEY
        price_id = getattr(settings, f"STRIPE_PRICE_{plan.upper()}_MONTHLY", None)
        if not price_id:
            raise HTTPException(503, f"Price ID not configured for {plan}")

        session = stripe.checkout.Session.create(
            mode="subscription",
            payment_method_types=["card"],
            line_items=[{"price": price_id, "quantity": 1}],
            success_url="https://app.autofix.ai/billing?success=1",
            cancel_url="https://app.autofix.ai/billing?cancelled=1",
            metadata={"org_id": str(current_user.org_id), "plan": plan},
        )
        return {"checkout_url": session.url, "session_id": session.id}
    except ImportError:
        raise HTTPException(503, "stripe package not installed")

@router.post("/webhook")
async def stripe_webhook(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    """Handle Stripe webhook events."""
    if not settings.STRIPE_WEBHOOK_SECRET:
        return {"status": "ignored"}

    import hmac, hashlib
    body = await request.body()
    sig = request.headers.get("stripe-signature", "")

    try:
        import stripe
        event = stripe.Webhook.construct_event(body, sig, settings.STRIPE_WEBHOOK_SECRET)
    except Exception as e:
        raise HTTPException(400, str(e))

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        org_id = session.get("metadata", {}).get("org_id")
        plan = session.get("metadata", {}).get("plan", "indie")
        if org_id:
            import uuid
            result = await db.execute(select(Organization).where(Organization.id == uuid.UUID(org_id)))
            org = result.scalar_one_or_none()
            if org:
                plan_data = PLANS.get(plan, PLANS["indie"])
                org.plan = plan
                org.stripe_customer_id = session.get("customer")
                org.stripe_subscription_id = session.get("subscription")
                org.repairs_per_month = plan_data["repairs_per_month"]
                org.seats = plan_data["seats"]
                await db.commit()

    return {"status": "ok"}

@router.get("/usage")
async def get_usage(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Current billing period usage."""
    from sqlalchemy import func
    from datetime import datetime, timezone, timedelta
    from app.models.models import RepairSession

    start_of_month = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0)
    repairs_this_month = await db.scalar(
        select(func.count(RepairSession.id)).where(
            RepairSession.org_id == current_user.org_id,
            RepairSession.created_at >= start_of_month,
        )
    )
    result = await db.execute(select(Organization).where(Organization.id == current_user.org_id))
    org = result.scalar_one_or_none()
    return {
        "plan": org.plan if org else "free",
        "repairs_used": repairs_this_month or 0,
        "repairs_limit": org.repairs_per_month if org else 50,
        "period_start": start_of_month.isoformat(),
    }
