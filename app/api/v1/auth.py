"""AutoFix AI v5.0 — Auth API"""
from __future__ import annotations
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token, create_refresh_token,
    hash_password, verify_password, generate_api_key,
)
from app.dependencies import get_current_user, CurrentUser
from app.models.models import Organization, RefreshToken, User

router = APIRouter()
limiter = Limiter(key_func=get_remote_address)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8)
    display_name: str | None = None
    org_name: str = Field(..., min_length=2)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60


@router.post("/register", status_code=status.HTTP_201_CREATED)
@limiter.limit(f"{settings.RATE_LIMIT_AUTH_PER_MINUTE}/minute")
async def register(
    request: Request,
    body: RegisterRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Register a new org + admin user."""
    existing = await db.execute(select(User).where(User.email == body.email))
    if existing.scalar_one_or_none():
        raise HTTPException(409, "Email already registered")

    slug = body.org_name.lower().replace(" ", "-")[:50]
    org = Organization(
        name=body.org_name,
        slug=slug + "-" + str(uuid.uuid4())[:6],
        plan="free",
        repairs_per_month=50,
    )
    db.add(org)
    await db.flush()

    user = User(
        org_id=org.id,
        email=body.email,
        display_name=body.display_name,
        password_hash=hash_password(body.password),
        role="owner",
        is_active=True,
        is_verified=False,
    )
    db.add(user)
    await db.commit()

    return {"message": "Registered successfully", "org_id": str(org.id), "user_id": str(user.id)}


@router.post("/login")
@limiter.limit(f"{settings.RATE_LIMIT_AUTH_PER_MINUTE}/minute")
async def login(
    request: Request,
    body: LoginRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    """Login and receive JWT + refresh token."""
    result = await db.execute(select(User).where(User.email == body.email, User.is_active == True))
    user = result.scalar_one_or_none()

    if not user or not user.password_hash or not verify_password(body.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")

    access  = create_access_token(str(user.id), str(user.org_id), user.role)
    raw_rt, rt_hash = create_refresh_token()

    rt = RefreshToken(
        user_id=user.id,
        token_hash=rt_hash,
        expires_at=datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(rt)
    user.last_login_at = datetime.now(timezone.utc)
    await db.commit()

    return TokenResponse(access_token=access, refresh_token=raw_rt)


@router.post("/refresh")
async def refresh(body: dict, db: Annotated[AsyncSession, Depends(get_db)]) -> TokenResponse:
    raw_rt = body.get("refresh_token", "")
    rt_hash = hashlib.sha256(raw_rt.encode()).hexdigest()

    result = await db.execute(
        select(RefreshToken).where(
            RefreshToken.token_hash == rt_hash,
            RefreshToken.is_revoked == False,
        )
    )
    rt = result.scalar_one_or_none()
    if not rt or rt.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        raise HTTPException(401, "Invalid or expired refresh token")

    user_result = await db.execute(select(User).where(User.id == rt.user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(401, "User not found")

    rt.is_revoked = True
    raw_new, hash_new = create_refresh_token()
    new_rt = RefreshToken(
        user_id=user.id,
        token_hash=hash_new,
        expires_at=datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(new_rt)
    await db.commit()

    return TokenResponse(
        access_token=create_access_token(str(user.id), str(user.org_id), user.role),
        refresh_token=raw_new,
    )


@router.post("/logout")
async def logout(body: dict, db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    raw_rt = body.get("refresh_token", "")
    rt_hash = hashlib.sha256(raw_rt.encode()).hexdigest()
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == rt_hash))
    rt = result.scalar_one_or_none()
    if rt:
        rt.is_revoked = True
        await db.commit()
    return {"message": "Logged out"}


@router.post("/api-key")
async def create_api_key(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict:
    """Generate an API key for the current org (owner only)."""
    if current_user.role not in ("owner", "admin"):
        raise HTTPException(403, "Only org owners can generate API keys")

    raw_key, key_hash = generate_api_key()
    result = await db.execute(select(Organization).where(Organization.id == current_user.org_id))
    org = result.scalar_one_or_none()
    if org:
        org.api_key_hash = key_hash
        await db.commit()

    return {
        "api_key": raw_key,
        "prefix": raw_key[:8] + "...",
        "warning": "This key will not be shown again. Store it securely.",
    }


@router.get("/me")
async def get_me(current_user: Annotated[CurrentUser, Depends(get_current_user)]) -> dict:
    return {
        "id": str(current_user.id),
        "org_id": str(current_user.org_id),
        "email": current_user.email,
        "role": current_user.role,
        "scopes": current_user.scopes,
    }
