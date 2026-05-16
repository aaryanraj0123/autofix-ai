# AutoFix AI v5.0 — Complete Setup Guide

> **Audit performed:** May 2026  
> **All 22 bugs and vulnerabilities listed below have been fixed in this release.**

---

## Bug & Vulnerability Register (L99 Audit)

| # | Severity | File | Bug | Fix |
|---|----------|------|-----|-----|
| 1 | 🔴 CRITICAL | `dependencies.py` | API key lookup iterates ALL orgs — O(n) timing oracle / brute-force vector | Direct indexed hash lookup |
| 2 | 🔴 CRITICAL | `security.py` | JWT keys stored in `/tmp` — ephemeral in containers, world-readable | Named volume `/app/keys`, chmod 700/600 |
| 3 | 🔴 CRITICAL | `docker-compose.yml` | `docker.sock` mounted in api+worker — full container escape to host root | Removed; use Docker-in-Docker sidecar if needed |
| 4 | 🔴 CRITICAL | `docker-compose.yml` | `GF_SECURITY_ADMIN_PASSWORD: admin` hardcoded | Read from `GRAFANA_ADMIN_PASSWORD` env var |
| 5 | 🔴 CRITICAL | `main.py` | `/metrics` endpoint public — leaks internals | Protected by `PROMETHEUS_AUTH_TOKEN` bearer check |
| 6 | 🔴 CRITICAL | `main.py` | No `Content-Security-Policy` header | Added CSP + Permissions-Policy headers |
| 7 | 🔴 CRITICAL | `docker-compose.yml` | `SECRET_KEY: dev-secret-change-in-prod` hardcoded | `${SECRET_KEY:?must be set}` — fails fast if missing |
| 8 | 🔴 HIGH | `config.py` | `ENVIRONMENT=test` crashes Pydantic `Literal` validation — all CI runs fail at startup | Added `"testing"` to Literal |
| 9 | 🔴 HIGH | `config.py` | `celery_backend` returns `postgresql://` — Celery rejects it silently | Returns `db+postgresql://` |
| 10 | 🔴 HIGH | `repairs.py` | DB session reused inside SSE generator after potential timeout | Fresh `AsyncSessionFactory()` session for terminal persist |
| 11 | 🔴 HIGH | `repairs.py` | `uuid.UUID(session_id)` bare — malformed UUID returns 500 | `_parse_session_uuid()` returns 400 |
| 12 | 🔴 HIGH | `alembic.ini` | Hardcoded `sqlalchemy.url` — ignores `DATABASE_URL` env var in CI | Placeholder replaced by `env.py` at runtime |
| 13 | 🟠 HIGH | *(missing)* | `.gitignore` absent — `.env`, `*.pem`, `__pycache__` could be committed | Added comprehensive `.gitignore` |
| 14 | 🟠 HIGH | `dependencies.py` | Redis pool never closed on shutdown — resource leak | `close_redis()` called in lifespan shutdown |
| 15 | 🟠 HIGH | `repairs.py` | `submit_feedback` creates new Redis connection per request | Injects shared pool via `Depends(get_redis)` |
| 16 | 🟠 HIGH | `repairs.py` | Billing fail-open in production — Redis outage grants free repairs | `BILLING_FAIL_CLOSED=true` returns 503 in prod |
| 17 | 🟡 MEDIUM | `requirements.txt` | `pytest`, `pytest-asyncio`, `pytest-cov` not in requirements — CI-only | Added to `requirements.txt` |
| 18 | 🟡 MEDIUM | `repairs.py` | `submit_feedback` endpoint has no rate limit | Added `@limiter.limit` |
| 19 | 🟡 MEDIUM | `.github/workflows/ci.yml` | No Trivy container image scan | Added `aquasecurity/trivy-action` |
| 20 | 🟡 MEDIUM | *(missing)* | No `dependabot.yml` — zero automated dependency updates | Added for pip, actions, go, cargo |
| 21 | 🟡 MEDIUM | `docker-compose.yml` | Worker and beat have no healthchecks | Added healthchecks to both |
| 22 | 🟡 MEDIUM | `docker-compose.yml` | Loki + Promtail referenced in configs but absent from compose | Added both services |
| 23 | 🟡 MEDIUM | *(missing)* | No `.dockerignore` — tests/docs/secrets copied into prod image | Added comprehensive `.dockerignore` |
| 24 | 🟡 MEDIUM | `main.py` | `/health` leaks `version` + `environment` in production | Stripped in `is_production` mode |

---

## Flow 1 — Local Development

### Prerequisites
```bash
# Required
python 3.12+
docker + docker compose v2
git

# Optional (for local LLM)
~8GB RAM for Qwen2.5-Coder-7B
```

### Step 1 — Clone & Secrets
```bash
git clone https://github.com/YOUR_ORG/autofix-ai.git
cd autofix-ai

cp .env.example .env
```

Edit `.env` — set these at minimum:
```bash
# Generate
SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(64))")
GRAFANA_ADMIN_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
PROMETHEUS_AUTH_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")

# Paste into .env
echo "SECRET_KEY=$SECRET_KEY" >> .env
echo "GRAFANA_ADMIN_PASSWORD=$GRAFANA_ADMIN_PASSWORD" >> .env
echo "PROMETHEUS_AUTH_TOKEN=$PROMETHEUS_AUTH_TOKEN" >> .env
```

### Step 2 — Start Infrastructure
```bash
# Start all core services (DB, Redis, observability)
docker compose up -d postgres redis prometheus grafana loki promtail

# Wait for DB healthy
docker compose ps
```

### Step 3 — Python Environment
```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

pip install -r requirements.txt
```

### Step 4 — Database Setup
```bash
# Migrations
alembic upgrade head

# Seed data (default org + rules + patterns)
python -m seeds.run_all
```

### Step 5 — Run API
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### Step 6 — Run Celery Worker (separate terminal)
```bash
celery -A app.tasks.repair_tasks.celery_app worker \
  --queues=urgent,batch,maintenance \
  --concurrency=4 \
  --loglevel=info
```

### Step 7 — Verify
```bash
# Health
curl http://localhost:8000/health

# Register + login
curl -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"dev@example.com","password":"Test1234!","org_name":"Dev Org"}'

# Get token
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"dev@example.com","password":"Test1234!"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# Submit a repair
curl -X POST http://localhost:8000/api/v1/repairs \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"traceback":"Traceback (most recent call last):\n  File \"app.py\", line 5\n    x = 1/0\nZeroDivisionError: division by zero","validation_level":"basic"}'
```

### Step 8 — Local LLM (Optional, saves API costs)
```bash
# Download model (~4GB)
mkdir -p models
wget -O models/qwen2.5-coder-7b-instruct-q4_k_m.gguf \
  "https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/resolve/main/qwen2.5-coder-7b-instruct-q4_k_m.gguf"

# Start llama.cpp with model volume
docker compose --profile llm up -d llamacpp
```

### Running Tests
```bash
# Unit tests
pytest tests/test_core.py -v --cov=app --cov-report=term-missing

# Integration tests (requires DB+Redis running)
pytest tests/integration/ -v

# Full suite
pytest tests/ -v --ignore=tests/e2e
```

---

## Flow 2 — GitHub & GitHub Actions CI/CD

### Step 1 — Repository Secrets
In your repo: **Settings → Secrets and variables → Actions**

| Secret Name | Description |
|-------------|-------------|
| `POSTGRES_PASSWORD` | DB password for CI |
| `ANTHROPIC_API_KEY` | Optional — for LLM tests |
| `CODECOV_TOKEN` | Coverage reporting |
| `GRAFANA_ADMIN_PASSWORD` | Grafana admin (for staging deploy) |

For the **production environment** (Settings → Environments → production):

| Secret Name | Description |
|-------------|-------------|
| `SECRET_KEY` | 64-char random string |
| `DATABASE_URL` | Production DB URL |
| `REDIS_URL` | Production Redis URL |
| `ANTHROPIC_API_KEY` | API key |
| `SENTRY_DSN` | Error tracking |
| `PROMETHEUS_AUTH_TOKEN` | Protect /metrics |
| `GRAFANA_ADMIN_PASSWORD` | Grafana password |

### Step 2 — What CI Does (per PR/push)
```
test-python     → ruff + black + pytest + coverage
test-rust       → fmt + clippy + test + build
test-go         → vet + test + build
security        → bandit SAST + pip-audit CVE scan
docker-build    → build API+Gateway images + Trivy CVE scan
integration     → alembic migrations + seed + integration tests
publish         → push to GHCR (main branch only, after all pass)
```

### Step 3 — Branch Strategy
```
main        ← production, protected, requires PR + 2 reviews + all CI green
develop     ← staging, auto-deploy on push
feature/*   ← PR targets develop
hotfix/*    ← PR targets main directly
```

### Step 4 — Enable Branch Protection
Settings → Branches → Add rule for `main`:
- [x] Require pull request reviews (2)
- [x] Require status checks: `test-python`, `test-rust`, `test-go`, `docker-build`, `security`
- [x] Require branches to be up to date
- [x] Restrict pushes to matching branches

### Step 5 — Dependabot
The `.github/dependabot.yml` file will auto-create PRs every Monday for:
- Python (pip)
- GitHub Actions
- Go (gateway)
- Rust (autofix_core)

Edit `YOUR_GITHUB_USERNAME` in the file to assign yourself as reviewer.

---

## Flow 3 — Deployment (Production)

### Option A — Railway (Recommended for Solo/Team)

```bash
# Install Railway CLI
npm install -g @railway/cli
railway login

# Create project
railway init autofix-ai

# Add services
railway add --name postgres   --image pgvector/pgvector:pg17
railway add --name redis       --image redis:8.0-alpine
railway add --name api         --dockerfile docker/api.Dockerfile --target production
railway add --name worker      --dockerfile docker/api.Dockerfile --target production
```

Set env vars:
```bash
railway variables set \
  SECRET_KEY="$(python3 -c "import secrets; print(secrets.token_urlsafe(64))")" \
  ENVIRONMENT=production \
  BILLING_FAIL_CLOSED=true \
  PROMETHEUS_AUTH_TOKEN="$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")" \
  GRAFANA_ADMIN_PASSWORD="$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")"

# Set DATABASE_URL and REDIS_URL from Railway's internal URLs
```

Deploy:
```bash
railway up
```

### Option B — VPS / Bare Metal (Ubuntu 24.04)

#### 1. Server Hardening
```bash
# Create deploy user
adduser autofix
usermod -aG docker autofix
su - autofix

# Install Docker
curl -fsSL https://get.docker.com | sh

# Create app directory
mkdir -p /opt/autofix-ai
cd /opt/autofix-ai
```

#### 2. Clone & Configure
```bash
git clone https://github.com/YOUR_ORG/autofix-ai.git .

# Create production .env
cp .env.example .env
nano .env
```

**Production `.env` checklist:**
```bash
ENVIRONMENT=production
SECRET_KEY=<64-char-random>
POSTGRES_PASSWORD=<strong-random-password>
DATABASE_URL=postgresql+asyncpg://autofix:<POSTGRES_PASSWORD>@postgres:5432/autofix
REDIS_URL=redis://redis:6379/0
JWT_KEY_DIR=/app/keys
BILLING_FAIL_CLOSED=true
PROMETHEUS_AUTH_TOKEN=<random-token>
GRAFANA_ADMIN_PASSWORD=<strong-password>
ANTHROPIC_API_KEY=<your-key>
SENTRY_DSN=<your-dsn>
```

#### 3. Start Services
```bash
# Run migrations first (one-time)
docker compose run --rm migrate

# Start all services
docker compose up -d

# Verify
docker compose ps
docker compose logs api --tail=50
```

#### 4. HTTPS with nginx + Certbot
```bash
# Install certbot
sudo snap install --classic certbot

# Get certificate
sudo certbot certonly --standalone -d api.yourdomain.com

# Update nginx.conf with your domain, then:
docker compose up -d gateway
```

#### 5. Production Hardening Checklist
```bash
# Firewall: only expose 80, 443 to internet; close 5432, 6379, 9090
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 22/tcp
sudo ufw enable

# Verify docker.sock is NOT mounted in api/worker
docker inspect autofix-v5-api-1 | grep docker.sock
# Should return empty

# Verify JWT keys on persistent volume (not /tmp)
docker exec autofix-v5-api-1 ls -la /app/keys/
# Should show private.pem (mode 600) and public.pem (mode 644)

# Verify /metrics requires auth
curl http://localhost:8000/metrics
# Should return 401

# Verify health endpoint does not leak version in prod
curl http://localhost:8000/health
# Should NOT include "version" or "environment" keys

# Verify CSP header
curl -I http://localhost:8000/api/v1/ping | grep Content-Security-Policy
```

#### 6. Backup Strategy
```bash
# Daily DB backup
cat > /etc/cron.d/autofix-backup << 'CRON'
0 2 * * * autofix docker exec autofix-v5-postgres-1 pg_dump -U autofix autofix | gzip > /backups/autofix-$(date +\%Y\%m\%d).sql.gz
CRON

mkdir -p /backups
chown autofix:autofix /backups
```

#### 7. Monitoring
```bash
# Grafana: http://your-server:3001
# Login: admin / <GRAFANA_ADMIN_PASSWORD from .env>

# Prometheus: http://your-server:9090 (firewall this — internal only)

# Application logs (structured JSON)
docker compose logs api -f | jq .
```

### Option C — Docker Swarm / Kubernetes

For Kubernetes, convert with:
```bash
pip install kompose
kompose convert -f docker-compose.yml
kubectl apply -f .
```

Required adjustments for k8s:
- Use Kubernetes Secrets (not env vars) for all secrets
- Use a PersistentVolumeClaim for `jwt_keys`
- Add `NetworkPolicy` to restrict pod-to-pod communication
- Use `HorizontalPodAutoscaler` for the api deployment

---

## Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SECRET_KEY` | ✅ Prod | random (dev only) | App secret, 64+ chars |
| `DATABASE_URL` | ✅ | localhost:5432 | asyncpg URL |
| `REDIS_URL` | ✅ | localhost:6379 | Redis URL |
| `JWT_KEY_DIR` | ✅ | `/app/keys` | Persistent key storage |
| `ENVIRONMENT` | ✅ | `development` | `development\|staging\|production\|testing` |
| `ANTHROPIC_API_KEY` | — | empty | Falls back to local LLM |
| `BILLING_FAIL_CLOSED` | ✅ Prod | `true` | 503 on billing outage |
| `PROMETHEUS_AUTH_TOKEN` | ✅ Prod | empty | Protects /metrics |
| `GRAFANA_ADMIN_PASSWORD` | ✅ | `changeme` | Grafana admin |
| `POSTGRES_PASSWORD` | — | `autofix` | For docker-compose postgres |
| `SENTRY_DSN` | — | empty | Error tracking |
| `GITHUB_APP_ID` | — | empty | PR commenting |
| `STRIPE_SECRET_KEY` | — | empty | Billing |

---

## Troubleshooting

**`ENVIRONMENT: test` crashes Pydantic**  
→ Use `ENVIRONMENT: testing` — the Literal now includes it.

**JWT tokens invalid after container restart**  
→ JWT keys were in `/tmp`. Ensure `JWT_KEY_DIR=/app/keys` and the `jwt_keys` named volume is mounted.

**Celery beat/worker silently fail to save results**  
→ `celery_backend` was `postgresql://` — now correctly `db+postgresql://`. Run `docker compose up -d` to pick up the fix.

**`/api/v1/repairs/{id}` returns 500 for non-UUID**  
→ Fixed. Returns 400 with `"Invalid session_id"` message now.

**`/metrics` returns 401**  
→ Expected. Set `Authorization: Bearer <PROMETHEUS_AUTH_TOKEN>` in Prometheus scrape config.

**Billing blocks all requests during Redis outage**  
→ Set `BILLING_FAIL_CLOSED=false` in non-production environments. In production, this is intentional.
