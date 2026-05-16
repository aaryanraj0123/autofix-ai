"""AutoFix AI v5.0 — Rules API"""
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Annotated
from app.core.database import get_db
from app.dependencies import get_current_user, CurrentUser
from app.models.models import RepairRule

router = APIRouter()

@router.get("")
async def list_rules(db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    result = await db.execute(select(RepairRule).where(RepairRule.is_active == True).order_by(RepairRule.priority))
    rules = result.scalars().all()
    return {"items": [{"id": r.rule_id, "name": r.name, "category": r.category,
                       "confidence": float(r.confidence), "hit_count": r.hit_count} for r in rules]}

@router.get("/{rule_id}")
async def get_rule(rule_id: str, db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    from fastapi import HTTPException
    result = await db.execute(select(RepairRule).where(RepairRule.rule_id == rule_id))
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "Rule not found")
    return {"id": rule.rule_id, "name": rule.name, "description": rule.description,
            "action_type": rule.action_type, "action_template": rule.action_template,
            "confidence": float(rule.confidence), "hit_count": rule.hit_count}
