"""
AutoFix AI v5.0 — Pydantic Schemas
Request/response models for all API endpoints.
"""
from __future__ import annotations
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


# ── Shared ────────────────────────────────────────────────────────────────────
class OrmBase(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_encoders={uuid.UUID: str})


# ── Repair ────────────────────────────────────────────────────────────────────
class RepairCreateRequest(BaseModel):
    traceback: str = Field(..., min_length=10, max_length=50_000)
    repo_path: str | None = None
    repo_url: str | None = None
    commit_sha: str | None = None
    branch: str | None = None
    validation_level: str = Field("basic", pattern="^(basic|imports|tests)$")
    allow_auto_apply: bool = True
    github_repo: str | None = None
    github_pr_number: int | None = None
    github_run_id: str | None = None


class RepairEventOut(BaseModel):
    type: str
    payload: dict[str, Any]
    at: str


class RepairSessionOut(OrmBase):
    id: str
    status: str
    fingerprint: str
    error_type: str
    error_message: str
    source_layer: str | None
    final_patch: str | None
    confidence: float | None
    iterations: int
    llm_cost_usd: float
    total_elapsed_ms: int | None
    explainability: dict[str, Any]
    validation_result: dict[str, Any]
    wiki_pages_used: list[str]
    events: list[RepairEventOut] = []
    created_at: str
    completed_at: str | None


class RepairListItem(OrmBase):
    id: str
    status: str
    error_type: str
    source_layer: str | None
    confidence: float | None
    llm_cost_usd: float
    total_elapsed_ms: int | None
    created_at: str


class RepairListResponse(BaseModel):
    items: list[RepairListItem]
    total: int
    limit: int
    offset: int


class FeedbackRequest(BaseModel):
    accepted: bool
    comment: str | None = None


# ── Auth ──────────────────────────────────────────────────────────────────────
class RegisterRequest(BaseModel):
    email: str = Field(..., pattern=r"^[^@]+@[^@]+\.[^@]+$")
    password: str = Field(..., min_length=8)
    display_name: str | None = None
    org_name: str = Field(..., min_length=2, max_length=100)


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 900  # 15 min


class RefreshRequest(BaseModel):
    refresh_token: str


class UserOut(BaseModel):
    id: str
    org_id: str
    email: str
    display_name: str | None
    role: str


# ── Memory ────────────────────────────────────────────────────────────────────
class MemoryEntryOut(BaseModel):
    id: str
    error_type: str
    error_category: str
    fix_description: str
    source_layer: str
    confidence: float
    success_count: int
    failure_count: int
    packages: list[str]
    last_used_at: str


class MemoryStatsOut(BaseModel):
    total_entries: int
    high_confidence_entries: int
    wiki_pages: int
    top_categories: dict[str, int] = {}


# ── Wiki ──────────────────────────────────────────────────────────────────────
class WikiPageOut(BaseModel):
    slug: str
    title: str
    content: str
    category: str
    error_types: list[str]
    packages: list[str]
    view_count: int


class WikiListItem(BaseModel):
    slug: str
    title: str
    category: str
    view_count: int


# ── Rules ─────────────────────────────────────────────────────────────────────
class RuleOut(BaseModel):
    id: str
    name: str
    description: str
    category: str
    error_types: list[str]
    action_type: str
    confidence: float
    hit_count: int
    priority: int


# ── Billing ───────────────────────────────────────────────────────────────────
class PlanInfo(BaseModel):
    name: str
    price_monthly: int
    repairs_per_month: int
    seats: int
    per_seat: bool = False


class CheckoutRequest(BaseModel):
    plan: str = Field(..., pattern="^(indie|team|enterprise)$")


class CheckoutResponse(BaseModel):
    checkout_url: str
    session_id: str


class UsageResponse(BaseModel):
    plan: str
    repairs_used: int
    repairs_limit: int
    period_start: str
    llm_cost_usd: float = 0.0


# ── GitHub ────────────────────────────────────────────────────────────────────
class CreatePRRequest(BaseModel):
    repo: str
    branch: str
    patch: str
    session_id: str
    installation_id: str
    commit_sha: str
    traceback_preview: str = ""


class CreatePRResponse(BaseModel):
    pr_url: str
    branch: str


# ── Health ────────────────────────────────────────────────────────────────────
class HealthResponse(BaseModel):
    status: str
    db: str
    version: str
    environment: str
    redis: str = "unknown"
    llm: str = "unknown"
