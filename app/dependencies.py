"""
AutoFix AI v5.0 — FastAPI Dependencies

FIX (critical): API key lookup was O(n) — fetched ALL orgs and iterated.
  Attack: timing oracle could enumerate orgs. Also burns DB I/O.
  Fix: look up org directly by api_key_hash (indexed column).

FIX: Redis pool not closed on shutdown — added cleanup hook.
FIX: Redis pool created lazily but never registered for lifespan cleanup.
"""
from __future__ import annotations
import hashlib
import uuid
from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis, from_url as redis_from_url
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import verify_access_token, verify_api_key
from app.models.models import Organization, User
from app.services.cache_service import CacheService
from app.services.memory_service import MemoryService
from app.services.llm_service import LLMService
from app.services.rule_engine import RuleEngine
from app.services.sandbox import SandboxService
from app.services.embedding_service import EmbeddingService
from app.services.repair_orchestrator import RepairOrchestrator

log = structlog.get_logger(__name__)

bearer = HTTPBearer(auto_error=False)


# ── Current User ──────────────────────────────────────────────────────────────
@dataclass
class CurrentUser:
    id: uuid.UUID
    org_id: uuid.UUID
    email: str
    role: str
    scopes: list[str]


async def get_current_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
) -> CurrentUser:
    """
    Authenticate via JWT Bearer token OR API key header.
    API key: X-API-Key header.
    JWT: Authorization: Bearer <token>.
    """
    # --- API Key path ---
    api_key = request.headers.get("X-API-Key")
    if api_key:
        # FIX: Hash the incoming key first, then do a direct indexed lookup.
        # Original code fetched ALL orgs and compared in Python — O(n) timing oracle.
        key_hash = hashlib.sha256(api_key.encode()).hexdigest()
        result = await db.execute(
            select(Organization).where(
                Organization.api_key_hash == key_hash,
                Organization.is_active == True,
            )
        )
        org = result.scalar_one_or_none()
        if not org:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
        return CurrentUser(
            id=uuid.UUID("00000000-0000-0000-0000-000000000000"),  # service account
            org_id=org.id,
            email="api@" + org.slug,
            role="api",
            scopes=["repairs:write", "repairs:read"],
        )

    # --- JWT path ---
    if not creds:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    try:
        payload = verify_access_token(creds.credentials)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")

    result = await db.execute(
        select(User).where(
            User.id == uuid.UUID(user_id),
            User.is_active == True,
        )
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")

    return CurrentUser(
        id=user.id,
        org_id=user.org_id,
        email=user.email,
        role=payload.get("role", "engineer"),
        scopes=payload.get("scopes", []),
    )


# ── Redis client (singleton per process, closed in lifespan) ──────────────────
_redis_pool: Redis | None = None


async def get_redis() -> Redis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = redis_from_url(
            settings.REDIS_URL,
            encoding="utf-8",
            decode_responses=False,
        )
    return _redis_pool


async def close_redis() -> None:
    """Called from lifespan shutdown — ensures clean connection teardown."""
    global _redis_pool
    if _redis_pool is not None:
        await _redis_pool.aclose()
        _redis_pool = None
        log.info("redis_pool_closed")


# ── Service singletons ────────────────────────────────────────────────────────
_rule_engine: RuleEngine | None = None
_llm_service: LLMService | None = None
_sandbox_service: SandboxService | None = None
_embedding_service: EmbeddingService | None = None


def get_rule_engine() -> RuleEngine:
    global _rule_engine
    if _rule_engine is None:
        _rule_engine = RuleEngine()
    return _rule_engine


def get_llm_service() -> LLMService:
    global _llm_service
    if _llm_service is None:
        _llm_service = LLMService()
    return _llm_service


def get_sandbox_service() -> SandboxService:
    global _sandbox_service
    if _sandbox_service is None:
        _sandbox_service = SandboxService()
    return _sandbox_service


def get_embedding_service() -> EmbeddingService:
    global _embedding_service
    if _embedding_service is None:
        _embedding_service = EmbeddingService()
    return _embedding_service


async def get_repair_orchestrator(
    redis: Annotated[Redis, Depends(get_redis)],
) -> RepairOrchestrator:
    return RepairOrchestrator(
        rule_engine=get_rule_engine(),
        cache_service=CacheService(redis),
        memory_service=MemoryService(),
        llm_service=get_llm_service(),
        sandbox_service=get_sandbox_service(),
        embedding_service=get_embedding_service(),
    )
