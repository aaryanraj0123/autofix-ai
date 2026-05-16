"""
AutoFix AI v5.0 — Async SQLAlchemy 2.0 database setup.
Connection pooling, session factory, health check.
"""
from __future__ import annotations
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncAttrs,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool


class Base(AsyncAttrs, DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


def _build_engine(database_url: str, is_production: bool) -> AsyncEngine:
    kwargs: dict = {"echo": False, "future": True}
    if is_production:
        kwargs.update({
            "pool_size": 20,
            "max_overflow": 40,
            "pool_pre_ping": True,
            "pool_recycle": 3600,
        })
    else:
        kwargs["poolclass"] = NullPool
    return create_async_engine(database_url, **kwargs)


def _make_engine_and_factory():
    """Lazy initialisation — avoids import-time DB connection."""
    try:
        from app.core.config import settings
        _engine = _build_engine(settings.DATABASE_URL, settings.is_production)
    except Exception:
        # Fallback for tests / scripts that don't have settings loaded yet
        import os
        url = os.environ.get("DATABASE_URL",
                             "postgresql+asyncpg://autofix:autofix@localhost:5432/autofix")
        _engine = _build_engine(url, False)

    _factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        _engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )
    return _engine, _factory


engine, AsyncSessionFactory = _make_engine_and_factory()


# ── FastAPI dependency ─────────────────────────────────────────────────────────
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yields one database session per HTTP request."""
    async with AsyncSessionFactory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# ── Script / task helper ───────────────────────────────────────────────────────
@asynccontextmanager
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Context manager for use outside FastAPI (Celery tasks, seeds, scripts)."""
    async with AsyncSessionFactory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
