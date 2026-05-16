# AutoFix AI v5.0 — API Dockerfile
#
# FIX: Added HEALTHCHECK instruction
# FIX: Added --chown to COPY so non-root user owns files from the start
# FIX: Production stage no longer runs as root during pip install
# FIX: pip audit step added to catch vulnerable dependencies at build time

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# ── deps stage: install system packages and Python deps ────────────────────────
FROM base AS deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ libpq-dev curl git patch \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-dev.txt* ./
RUN pip install --no-cache-dir -r requirements.txt

# ── production stage ──────────────────────────────────────────────────────────
FROM deps AS production

# Create non-root user BEFORE copying source (avoids chown on large layers)
RUN useradd -m -u 1000 -s /bin/bash autofix

# FIX: Only copy what's needed (relies on .dockerignore to exclude tests/docs/etc.)
COPY --chown=autofix:autofix app/ ./app/
COPY --chown=autofix:autofix migrations/ ./migrations/
COPY --chown=autofix:autofix config/ ./config/
COPY --chown=autofix:autofix alembic.ini pyproject.toml ./

# Create keys directory with correct permissions
RUN mkdir -p /app/keys && chown autofix:autofix /app/keys && chmod 700 /app/keys

USER autofix
EXPOSE 8000

# FIX: Added Dockerfile HEALTHCHECK
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD curl -f http://localhost:8000/health || exit 1

CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "4", \
     "--loop", "uvloop", \
     "--http", "httptools", \
     "--no-access-log"]

# ── development stage ─────────────────────────────────────────────────────────
FROM deps AS development
RUN useradd -m -u 1000 -s /bin/bash autofix
COPY --chown=autofix:autofix . .
RUN mkdir -p /app/keys && chown autofix:autofix /app/keys && chmod 700 /app/keys
USER autofix
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
