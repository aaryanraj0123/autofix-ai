# AutoFix AI v5.0 — Complete Codebase Manifest
## 108 files | 367 tests | 0 syntax errors

---

## Core Application (`app/`)

### `app/core/`
| File | Description |
|------|-------------|
| `config.py` | Pydantic Settings — all env vars, has_anthropic, is_production, cors_origins_list |
| `database.py` | Async SQLAlchemy 2.0 engine, AsyncSessionFactory, get_db, db_session |
| `security.py` | JWT RS256, Argon2id, API key SHA-256, JWKS endpoint, audit hash chain |

### `app/models/`
| File | Description |
|------|-------------|
| `models.py` | 11 SQLAlchemy models: Organization, User, RefreshToken, RepairSession, RepairAttempt, MemoryEntry (pgvector), RepairRule, AuditLog (hash chain), RepairEvent, OutboxMessage, WikiPage |

### `app/schemas/`
| File | Description |
|------|-------------|
| `schemas.py` | Pydantic v2 schemas for all API endpoints (request/response) |

### `app/services/` — The Core IP
| File | Description |
|------|-------------|
| `fingerprinting.py` | Sentry-inspired semantic fingerprinting. Blake3/SHA-256. Invariant to paths, line numbers, values. 12 error categories. key_term extraction. |
| `repair_orchestrator.py` | 5-tier async pipeline: rule→cache→vector→localLLM→anthropic. SSE events. AtomicRollback. Loop detection. _learn() on success. |
| `rule_engine.py` | YAML-driven + 15 built-in rules. 200+ patterns. Pattern regex searches both raw value and full error string. |
| `llm_service.py` | Dual backend: llama.cpp (primary, $0) + Anthropic (fallback). JSON parsing with fence stripping. Cost tracking. |
| `cache_service.py` | Two-tier: TTLCache L1 (~100ns) + Redis HASH L2 (~0.5ms). HINCRBY confidence updates. Pub/Sub invalidation. |
| `memory_service.py` | Second Brain: pgvector cosine ANN, confidence formula (success_rate×0.50+recency×0.20+frequency×0.30), auto wiki. |
| `sandbox.py` | gVisor+Docker isolation, AtomicWorkdir, 5-stage validation (syntax→imports→ruff→mypy→pytest), autoformat. |
| `embedding_service.py` | all-MiniLM-L6-v2 (384d), zero-vector fallback, batch encoding, normalization. |
| `context_builder.py` | Agentless-style token-budgeted file scoring for LLM prompts. Relevance scoring by traceback frame match. |
| `webhook_retry.py` | Transactional outbox, exponential backoff (60s→5m→20m→1h→4h→24h), HMAC-SHA256 signing, DLQ. |

### `app/api/v1/`
| File | Description |
|------|-------------|
| `auth.py` | Register, login (JWT+refresh), refresh, logout, API key generation, /me |
| `repairs.py` | POST (SSE stream, rate-limited), GET list, GET detail, POST feedback |
| `memory.py` | List entries, stats, wiki list, wiki detail |
| `rules.py` | List active rules, get rule detail |
| `billing.py` | Stripe checkout, webhook handler, usage endpoint. Plans: $0/$19/$29-seat/$59-seat. |
| `github.py` | Webhook handler (check_run failure, PR events, installation), PR creation |
| `admin.py` | Deep health, API key rotation/revocation, cache flush/stats, org stats, rule toggle, memory approve/reject, audit log, rate limit inspection |

### `app/middleware/`
| File | Description |
|------|-------------|
| `metrics.py` | Prometheus counters/histograms for every tier, track_repair, track_cache, track_llm_cost |
| `tracing.py` | OpenTelemetry spans (fingerprint, rule_engine, cache.l1, cache.l2, vector_search, llm.local, llm.anthropic, sandbox, memory.upsert, wiki.generate), TracingMiddleware, MetricsBridge |
| `startup.py` | Async L1 cache warmup from top-200 confidence entries |

### `app/tasks/`
| File | Description |
|------|-------------|
| `repair_tasks.py` | Celery app (acks_late, prefetch=1, concurrency=8, 4 queues). run_repair, run_urgent_repair, enqueue_github_repair, warm_cache, consolidate_memory, process_outbox, cleanup_expired_tokens. Beat schedule. |

### `app/repositories/`
| File | Description |
|------|-------------|
| `repositories.py` | RepairSessionRepository, MemoryRepository, RuleRepository, AuditRepository. Thin data access objects with keyset pagination support. |

### `app/db/`
| File | Description |
|------|-------------|
| `pagination.py` | O(1) keyset pagination with opaque base64 cursor. encode_cursor/decode_cursor. paginate_repair_sessions, paginate_memory_entries. |

---

## Database (`migrations/`)
| File | Description |
|------|-------------|
| `env.py` | Async Alembic environment |
| `versions/001_initial_schema.py` | Full schema: 11 tables, pgvector extension, HNSW index (m=24, ef_construction=128), all GIN indexes |

---

## Seeds (`seeds/`)
| File | Description |
|------|-------------|
| `seed_patterns.py` | 66 Python error patterns (ModuleNotFoundError×20, NameError×9, KeyError×4, ...) + get_seed_rules() |
| `run_all.py` | seed_orgs, seed_rules, seed_memory, seed_wiki, seed_embeddings |

---

## Configuration (`config/`)
| File | Description |
|------|-------------|
| `rules.yaml` | 50 YAML-defined repair rules with pattern_regex, action_template, confidence, priority |

---

## Rust Extension (`autofix_core/`)
| File | Description |
|------|-------------|
| `Cargo.toml` | pyo3=0.28.3, blake3=1.5.5, dashmap=6.1, LTO fat, strip=true |
| `src/lib.rs` | structural_hash_v2 (SHA-256), structural_hash_blake3 (3× faster), patch_is_duplicate (DashMap), clear_session, normalize_traceback, get_metrics |
| `src/seccomp.rs` | 70-syscall allowlist, gVisor Docker flag builder, Landlock path policy, is_path_allowed_in_sandbox |

---

## Go Gateway (`gateway/`)
| File | Description |
|------|-------------|
| `cmd/main.go` | Fasthttp server, JWT RS256 verify (golang-jwt + JWKS cache), token bucket rate limit (Redis Lua), SSE fan-out (broker goroutine), Prometheus on :9091 |
| `go.mod` | golang-jwt, fasthttp, redis, prometheus dependencies |

---

## Docker Infrastructure (`docker/`)
| File | Description |
|------|-------------|
| `api.Dockerfile` | Multi-stage: base→deps→production (4 uvicorn workers, uvloop, httptools) + development |
| `gateway.Dockerfile` | Distroless Go binary |
| `frontend.Dockerfile` | Multi-stage Node→nginx |
| `postgres/init.sql` | CREATE EXTENSION vector, pg_trgm, uuid-ossp |
| `clickhouse/init.sql` | repair_events analytics table, MergeTree, 2yr TTL |
| `prometheus/prometheus.yml` | Scrapes api:8000 and gateway:9091 |
| `grafana/dashboards/pipeline.json` | Pre-provisioned 9-panel repair pipeline dashboard |
| `grafana/dashboards/dashboards.yml` | Dashboard provisioning config |
| `grafana/datasources/prometheus.yml` | Prometheus datasource auto-provisioning |

---

## Frontend (`frontend/`)
| File | Description |
|------|-------------|
| `src/App.tsx` | Full 4-tab React dashboard: Live Demo (SSE stream) + Repair History + Second Brain + Architecture |
| `src/main.tsx` | React entry point |
| `src/index.css` | TailwindCSS base styles |
| `vite.config.ts` | Vite build config with proxy |
| `tailwind.config.js` | Dark theme config |
| `tsconfig.json` | TypeScript config |
| `package.json` | React 18, Vite, Tailwind, lucide-react, recharts |
| `nginx.conf` | SSE proxy config (proxy_buffering off) |
| `index.html` | Entry HTML |

---

## VS Code Extension (`vscode-extension/`)
| File | Description |
|------|-------------|
| `src/extension.ts` | Full extension: SSE streaming, TreeView history, code actions, API key auth, diff preview, patch apply, JWKs |
| `package.json` | Commands, keybindings, views, configuration schema |
| `tsconfig.json` | TypeScript config for Node.js extension target |

---

## GitHub App (`github-app/`)
| File | Description |
|------|-------------|
| `src/app.py` | FastAPI server: webhook handler, CI failure detection, traceback extraction, PR creation, HMAC verification |

---

## Python SDK (`sdk/`)
| File | Description |
|------|-------------|
| `autofix_ai.py` | pip install autofix-ai: AutoFixClient, @autofix decorator, RepairResult, CLI (autofix command) |
| `setup.py` | Package metadata for PyPI |

---

## Scripts
| File | Description |
|------|-------------|
| `scripts/health_check.py` | Pre-demo checklist: API, PostgreSQL+pgvector, Redis, llama.cpp, Celery, embeddings, Rust extension |
| `scripts/bench/latency_profile.py` | Latency profiler: RPS bursts, P50/P95/P99/P99.9 per tier, cache hit rate, SSE first-event latency |
| `scripts/eval/swe_bench_harness.py` | SWE-bench eval: resolve rate, tier breakdown, cost/fix, latency distribution, per-project stats |
| `scripts/dataset/bugsinpy_ingestor.py` | BugsInPy → training samples, Second Brain entries, eval inputs |
| `scripts/dataset/mine_all.py` | SO dump + GitHub commits + PyPI changelogs → ShareGPT JSONL |
| `scripts/finetune/colab_qlora.py` | Unsloth QLoRA fine-tune Qwen2.5-Coder-7B on Kaggle (free GPU) |

---

## Tests
| File | Tests | Description |
|------|-------|-------------|
| `tests/run_all_tests.py` | 243 | Core suite: 26 suites covering all services, security, models, docker, CI/CD |
| `tests/test_extended.py` | 124 | Extended suite: LLM, security attacks, admin, Celery, pagination, BugsInPy, SWE-bench, SSE, property tests |
| `tests/run_master.py` | — | Master runner: runs both suites, unified results |
| `tests/integration/test_pipeline.py` | — | Integration tests against live stack |
| `tests/e2e/test_repair_flow.py` | — | E2E tests: auth flow, repair SSE, rate limiting, header validation |

---

## DevOps & Documentation
| File | Description |
|------|-------------|
| `docker-compose.yml` | Full stack: postgres, redis, clickhouse, llamacpp, api, worker, beat, gateway, migrate, frontend, prometheus, grafana |
| `.github/workflows/ci.yml` | GitHub Actions: Python+Rust+Go+Docker+Integration+Security+GHCR publish |
| `.pre-commit-config.yaml` | ruff, black, isort, bandit, gitleaks, mypy, hadolint, cargo-fmt, cargo-clippy, go-fmt |
| `Makefile` | dev, prod, test, migrate, seed, rust-build, gateway-build, download-model, mine-data, finetune |
| `requirements.txt` | All Python deps pinned |
| `pyproject.toml` | pytest config, ruff/mypy/black settings |
| `.env.example` | All env vars documented |
| `alembic.ini` | Alembic configuration |
| `README.md` | Quick start, architecture, free LLM setup, revenue channels |
| `docs/DEPLOYMENT.md` | Phase-by-phase deployment guide through SOC 2 |
| `docs/PITCH_NUMBERS.py` | Every number pre-memorized for judge Q&A |
| `docs/SOC2_CONTROLS.md` | SOC 2 Type I controls checklist (implemented + TODO) |

---

## Summary Statistics

| Category | Count |
|----------|-------|
| Total files | 108 |
| Python files | 68 |
| Rust files | 2 |
| Go files | 2 |
| TypeScript/TSX | 4 |
| YAML/YML | 5 |
| JSON files | 5 |
| SQL files | 2 |
| Markdown docs | 5 |
| Config files | 6 |
| **Tests (core)** | **243** |
| **Tests (extended)** | **124** |
| **Tests (total)** | **367** |
| Syntax errors | 0 |
| Import errors | 0 |
| Critical files present | 53/53 |
