# AutoFix AI v5.0 — Production Deployment Guide

## Pre-flight Checklist

### Infrastructure Requirements
- [ ] PostgreSQL 16+ with pgvector extension
- [ ] Redis 8.0+
- [ ] Docker 24+ with Docker Compose v2
- [ ] (Optional) gVisor runtime: `sudo apt-get install runsc`
- [ ] (Optional) Rust 1.78+ for Rust extension
- [ ] (Optional) Go 1.23+ for gateway

### Secrets to Set
```bash
# Generate a secure secret key
python3 -c "import secrets; print(secrets.token_urlsafe(64))"

# Required
SECRET_KEY=<generated above>
DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/autofix
REDIS_URL=redis://host:6379/0

# LLM (at least one required)
ANTHROPIC_API_KEY=sk-ant-...         # OR
LOCAL_MODEL_URL=http://llamacpp:8081/v1  # Free local model

# GitHub App (Revenue Driver #1)
GITHUB_APP_ID=123456
GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n..."
GITHUB_WEBHOOK_SECRET=your-webhook-secret

# Stripe (Revenue Driver #2 & #3)
STRIPE_SECRET_KEY=sk_live_...
STRIPE_WEBHOOK_SECRET=whsec_...
STRIPE_PRICE_INDIE_MONTHLY=price_...
STRIPE_PRICE_TEAM_MONTHLY=price_...
STRIPE_PRICE_ENTERPRISE_MONTHLY=price_...
```

---

## Phase 1: Database Setup (Day 1)

```bash
# Start infrastructure
docker compose up -d postgres redis

# Wait for healthy
docker compose ps

# Run migrations (creates all tables + pgvector indexes)
docker compose run --rm migrate

# Verify pgvector HNSW index
docker compose exec postgres psql -U autofix -c "\d memory_entries"
```

---

## Phase 2: Local LLM Setup ($0 mode, Day 1)

```bash
# Download Qwen2.5-Coder-7B-Instruct Q4_K_M (~4.7 GB)
make download-model

# Start llama.cpp server
docker compose --profile llm up -d llamacpp

# Verify it's responding
curl http://localhost:8081/health
```

---

## Phase 3: Build Rust Extension (Day 2)

```bash
# Install maturin
pip install maturin

# Build and install (dev)
make rust-build

# Verify
python3 -c "import autofix_core; print(autofix_core.get_metrics())"

# Build optimized release (for production)
make rust-build-release
```

Performance impact: Fingerprinting becomes 10-15× faster.

---

## Phase 4: Run API + Worker (Day 2)

```bash
# Development
make dev

# Production
docker compose up -d api worker beat gateway frontend
docker compose logs -f api
```

---

## Phase 5: GitHub App (Week 1)

### Create GitHub App
1. Go to github.com/settings/apps/new
2. Set:
   - Homepage: https://autofix.ai
   - Webhook URL: https://your-domain.com/api/v1/github/webhook
   - Permissions: `checks:read`, `contents:write`, `pull_requests:write`
   - Events: `check_run`, `pull_request`, `push`
3. Generate private key → save as `GITHUB_APP_PRIVATE_KEY`

### Test webhook locally
```bash
# Install smee.io for local testing
npx smee-client --url https://smee.io/your-channel --target http://localhost:8000/api/v1/github/webhook
```

---

## Phase 6: Stripe Billing (Week 1)

### Create products in Stripe Dashboard
```bash
# Create products and prices via Stripe CLI
stripe products create --name="AutoFix AI Indie" --description="500 repairs/month"
stripe prices create --product=prod_xxx --unit-amount=1900 --currency=usd --recurring[interval]=month

stripe products create --name="AutoFix AI Team"
stripe prices create --product=prod_yyy --unit-amount=2900 --currency=usd --recurring[interval]=month

stripe products create --name="AutoFix AI Enterprise"
stripe prices create --product=prod_zzz --unit-amount=5900 --currency=usd --recurring[interval]=month
```

### Configure webhook
```bash
stripe listen --forward-to localhost:8000/api/v1/billing/webhook
```

---

## Phase 7: Fine-tuning (Week 2-4)

### Mine training data
```bash
python scripts/dataset/mine_all.py --source all --limit 50000 --output data/repair_dataset.jsonl
```

### Fine-tune on Kaggle (free 30hr/week)
1. Upload `scripts/finetune/colab_qlora.py` to Kaggle
2. Set accelerator: GPU T4 × 2
3. Run training (~8-12 hours for 3 epochs on 60K samples)
4. Download GGUF: `autofix_qwen25_coder_7b/model-q4_k_m.gguf`
5. Copy to Docker volume: `cp model.gguf /var/lib/docker/volumes/autofix-v5_model_data/_data/`

---

## Phase 8: Observability (Week 2)

```bash
# Start monitoring stack
docker compose up -d prometheus grafana

# Open Grafana
open http://localhost:3001  # admin/admin

# Import dashboard
# Dashboard is auto-provisioned from docker/grafana/dashboards/pipeline.json
```

### Key metrics to watch
- `autofix_repairs_total{source_layer="rule"}` — rule engine hit rate
- `autofix_llm_cost_usd_total` — cumulative LLM spend
- `autofix_repair_duration_seconds` — latency by tier
- `autofix_cache_hits_total{tier="l1"}` — L1 cache efficiency

---

## Phase 9: SOC 2 Type I (Month 2-4)

**Required for enterprise deals.** Cost: ~$15-25K, timeline: 3-4 months.

Tools: Vanta (~$7K/yr) or Drata (~$10K/yr) for automated evidence collection.

Controls to implement first:
1. Access control (already: RBAC + JWT RS256 ✓)
2. Audit logging (already: tamper-evident hash chain ✓)
3. Data encryption (already: TLS in transit, Argon2id passwords ✓)
4. Incident response procedure (write document)
5. Change management (already: GitHub + CI/CD ✓)
6. Backup and recovery (add: pg_dump cron)

---

## Phase 10: ClickHouse Analytics (>10M events)

Migration trigger: when PostgreSQL `repair_events` table exceeds 10M rows.

```bash
# Switch to ClickHouse analytics
CLICKHOUSE_ENABLED=true

# Migrate historical data
docker compose exec clickhouse clickhouse-client \
  --query "INSERT INTO autofix_analytics.repair_events SELECT * FROM source_pg"
```

---

## Scaling Thresholds

| Metric | Current Stack | Upgrade At |
|---|---|---|
| Concurrent SSE | Go gateway, unlimited | — |
| Vector search | pgvector HNSW | >10M entries → Qdrant |
| Cache | Redis 8.0 HASH | >100K keys → Redis Cluster |
| Repair queue | Celery + Redis | >1K jobs/min → Kafka |
| DB connections | asyncpg pool=20 | >500 concurrent → PgBouncer |
| Analytics | PostgreSQL | >10M rows → ClickHouse |

---

## First 10 Customers Checklist (Critical Path)

1. [ ] Post on r/Python with demo video
2. [ ] LinkedIn post: "Built this in 30 days" + demo
3. [ ] Product Hunt launch (Saturday)
4. [ ] Reach out to 5 Python shops directly
5. [ ] GitHub repo with compelling README + demo gif
6. [ ] Set up Stripe test mode + beta pricing ($9 instead of $19)
7. [ ] Create 3-minute demo video (Loom)
8. [ ] Set up Discord for user community
9. [ ] Implement usage alerts (email at 80% of plan limit)
10. [ ] Add `from autofix_ai import autofix; autofix()` Python package
