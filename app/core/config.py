from __future__ import annotations
import secrets
from functools import lru_cache
from typing import Literal
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── App ──────────────────────────────────────────────────────────────────
    APP_NAME: str = "AutoFix AI"
    VERSION: str = "5.0.0"
    # FIX: added "testing" so CI (ENVIRONMENT=testing) does not crash Pydantic
    ENVIRONMENT: Literal["development", "staging", "production", "testing"] = "development"
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"

    # ── Security ─────────────────────────────────────────────────────────────
    SECRET_KEY: str = Field(default_factory=lambda: secrets.token_urlsafe(64))
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    ALGORITHM: str = "RS256"
    # FIX: JWT keys must live on persistent volume, not /tmp (ephemeral in containers)
    JWT_KEY_DIR: str = "/app/keys"

    # ── Database ──────────────────────────────────────────────────────────────
    DATABASE_URL: str = "postgresql+asyncpg://autofix:autofix@localhost:5432/autofix"
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 40
    DATABASE_ECHO: bool = False

    # ── Redis ─────────────────────────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"
    CACHE_TTL_SECONDS: int = 3600
    L1_CACHE_SIZE: int = 2048
    L1_CACHE_TTL: int = 300

    # ── LLM — Anthropic ───────────────────────────────────────────────────────
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-4-20250514"

    # ── LLM — Local (llama.cpp) ────────────────────────────────────────────────
    LOCAL_MODEL_URL: str = "http://localhost:8081/v1"
    LOCAL_MODEL_NAME: str = "qwen2.5-coder-7b-instruct-q4_k_m"
    LOCAL_MODEL_TIMEOUT: int = 120
    LOCAL_MODEL_MAX_TOKENS: int = 2048
    LOCAL_MODEL_TEMPERATURE: float = 0.1
    LLM_PREFER_LOCAL: bool = True

    # ── LLM — Pipeline ────────────────────────────────────────────────────────
    LLM_MAX_ITERATIONS: int = 5
    LLM_CONFIDENCE_THRESHOLD: float = 0.80

    # ── Embeddings ─────────────────────────────────────────────────────────────
    EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    EMBEDDING_DIM: int = 384
    VECTOR_SIMILARITY_THRESHOLD: float = 0.88
    VECTOR_AUTO_APPLY_THRESHOLD: float = 0.95

    # ── Sandbox ────────────────────────────────────────────────────────────────
    REPAIR_TIMEOUT_SECONDS: int = 120
    SANDBOX_MEMORY_MB: int = 256
    SANDBOX_CPU_LIMIT: float = 0.5
    SANDBOX_TIMEOUT_SECONDS: int = 30
    SANDBOX_PID_LIMIT: int = 64
    ALLOW_PYPI_IN_SANDBOX: bool = False

    # ── Rate limiting ─────────────────────────────────────────────────────────
    RATE_LIMIT_REPAIRS_PER_MINUTE: int = 10
    RATE_LIMIT_AUTH_PER_MINUTE: int = 5
    RATE_LIMIT_FEEDBACK_PER_MINUTE: int = 30   # FIX: new — was missing

    # ── CORS ──────────────────────────────────────────────────────────────────
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    # ── GitHub ────────────────────────────────────────────────────────────────
    GITHUB_APP_ID: str = ""
    GITHUB_APP_PRIVATE_KEY: str = ""
    GITHUB_WEBHOOK_SECRET: str = ""
    GITHUB_CLIENT_ID: str = ""
    GITHUB_CLIENT_SECRET: str = ""

    # ── Stripe ────────────────────────────────────────────────────────────────
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""

    # ── Observability ─────────────────────────────────────────────────────────
    SENTRY_DSN: str = ""
    PROMETHEUS_ENABLED: bool = True
    PROMETHEUS_AUTH_TOKEN: str = ""  # FIX: bearer token to protect /metrics
    OTEL_ENDPOINT: str = ""

    # ── Auto-apply ────────────────────────────────────────────────────────────
    AUTO_APPLY_ENABLED_GLOBALLY: bool = False

    # ── Billing behaviour ─────────────────────────────────────────────────────
    # FIX: fail-closed by default — Redis outage must NOT grant free repairs
    BILLING_FAIL_CLOSED: bool = True

    # ── Grafana (read from env, never hardcoded) ───────────────────────────────
    GRAFANA_ADMIN_PASSWORD: str = Field(default="changeme")

    # ── Computed properties ───────────────────────────────────────────────────
    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",")]

    @property
    def celery_broker(self) -> str:
        return self.REDIS_URL

    @property
    def celery_backend(self) -> str:
        # FIX: Celery SQLAlchemy backend needs "db+postgresql://" prefix.
        # Original returned bare "postgresql://" which Celery rejects silently.
        sync_url = self.DATABASE_URL.replace("+asyncpg", "")
        if sync_url.startswith("postgresql://"):
            return "db+" + sync_url
        return sync_url

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def is_testing(self) -> bool:
        return self.ENVIRONMENT == "testing"

    @property
    def has_anthropic(self) -> bool:
        return bool(self.ANTHROPIC_API_KEY)

    @property
    def has_local_llm(self) -> bool:
        return bool(self.LOCAL_MODEL_URL)

    @property
    def otel_enabled(self) -> bool:
        return bool(self.OTEL_ENDPOINT)

    @field_validator("SECRET_KEY")
    @classmethod
    def validate_secret_key(cls, v: str) -> str:
        if len(v) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters")
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
