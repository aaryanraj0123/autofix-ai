# AutoFix AI — CHANGELOG

## v5.0.0 (2025-04-30) — Trust-First Architecture

### New: Trust & Safety Layer
- **ConfidenceGate** — Three-mode trust system (SAFE_AUTO_APPLY / LLM_REVIEW / SUGGEST_ONLY). LLM patches never auto-apply.
- **ExplainabilityEngine** — Every fix explains root cause, evidence, and what was refused in developer language
- **MemoryCurator** — Curated Second Brain writes. Reverted fixes trigger quarantine + admin alert.
- **ActiveLearningLoop** — Safe feedback processing. Human-approved signals only. No blind LLM training.
- **EvaluationCorpus** — Production outcome tracking (accepted/rejected/reverted). Real accuracy measurement.

### New: API Endpoints
- `POST /api/v1/repairs/batch` — Submit up to 20 repairs at once
- `POST /api/v1/repairs/{id}/apply` — Apply patch with gate enforcement
- `GET  /api/v1/repairs/{id}/diff` — Unified diff as HTML/text/JSON
- `GET  /api/v1/analytics` — Repair trends, cost, tier distribution
- `POST /api/v1/memory/import` — Bulk import from BugsInPy JSONL
- `POST /api/v1/orgs/{id}/webhooks` — Configure HMAC-signed webhooks
- `GET  /api/v1/rules/{id}/stats` — Per-rule hit rate and success rate
- `WS   /api/v1/ws/repairs` — WebSocket alternative to SSE

### New: Production Infrastructure
- Nginx reverse proxy with SSL, rate limiting, SSE proxy config
- Redis Sentinel HA configuration
- PostgreSQL streaming replication config
- ClickHouse analytics schema (3 materialized views)
- Loki + Promtail log aggregation
- Prometheus AlertManager rules (memory poisoning, cost spikes, revert rate)

### New: ML Pipeline
- `scripts/ml/cluster_errors.py` — Find new error pattern families
- `scripts/ml/embedding_regen.py` — Re-embed on model change
- `scripts/ml/abtest.py` — A/B framework for tier comparison
- `scripts/ml/augment.py` — Synthetic traceback augmentation

### New: Developer Experience
- `autofix-scan` CLI tool — Scan Python repos before CI fails
- `autofix-init` command — Generate `.autofix.yaml` interactively
- `github-action/action.yml` — Drop-in GitHub Actions integration
- `.autofix.yaml.example` — Config template for users
- `autofix-action@v1` entrypoint with step summary output

### Tests
- **458 total tests** (4 suites, up from 367)
- New: Trust Layer Suite (55 tests)
- New: Systems Suite (36 tests)
- All 458/458 passing

### Bug Fixes
- `KeyError: 'DATABASE_URL'` not extracting key_term — fixed dual-search in fingerprinter
- `RULE-003` YAML categories missing `key_error` — fixed
- `AuditLog.metadata` reserved name conflict — renamed to `extra_data`
- `.environ` false-positive in secrets detection — fixed with word boundary
- Confidence gate `refused_changes` field name inconsistency — fixed

---

## v4.0.0 (2025-04-15) — Enterprise Hardening

- PostgreSQL + pgvector Second Brain (HNSW m=24, ef_construction=128)
- Celery task queue with 4 priority levels
- Alembic migrations replacing `create_all()`
- Rate limiting via slowapi
- Docker-in-Docker via socket mount
- 367 tests, 243 core + 124 extended

## v3.0.0 (2025-03-01) — Architecture v3

- 5-tier repair pipeline (rule→cache→vector→localLLM→anthropic)
- Go gateway with fasthttp + JWT RS256 + SSE fan-out
- Rust PyO3 extension (Blake3 fingerprinting, DashMap loop detection)
- gVisor sandbox isolation

## v2.0.0 (2025-01-15) — Learning System

- Second Brain memory with confidence formula
- Semantic fingerprinting (invariant to paths/lines)
- Rule engine (15 built-in + 50 YAML rules)

## v1.0.0 (2024-12-01) — Initial Release

- FastAPI backend, SSE streaming
- Basic rule engine, SQLite cache
- GitHub App webhook handler
