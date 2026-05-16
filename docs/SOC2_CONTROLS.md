# AutoFix AI v5.0 — SOC 2 Type I Controls Checklist
## Enterprise Security & Compliance Readiness

**Timeline:** 3-4 months | **Cost:** ~$15-25K | **Tool:** Vanta or Drata

---

## CC1: Control Environment

### CC1.1 — Organizational Commitment to Integrity and Ethical Values
- [ ] Code of conduct document created
- [ ] Employee handbook updated with data handling policies
- [ ] Background check policy for employees with data access
- [x] **Audit logging implemented** (tamper-evident hash chain in `audit_logs` table)
- [x] **Role-based access control** (engineer/admin/owner roles in `users` table)

### CC1.2 — Board Oversight
- [ ] Security committee established (founder + advisor)
- [ ] Quarterly security review schedule documented
- [ ] Incident response policy approved by leadership

---

## CC2: Communication and Information

### CC2.1 — Internal Communication
- [x] **API documentation** (FastAPI `/docs` endpoint)
- [x] **Structured logging** (structlog JSON format, all requests logged)
- [x] **Request ID correlation** (`X-Request-ID` header on every response)
- [ ] Security policies communicated to all engineers
- [ ] Onboarding security training documented

### CC2.2 — External Communication
- [ ] Privacy policy published at autofix.ai/privacy
- [ ] Terms of service published at autofix.ai/terms
- [ ] Security disclosure policy at autofix.ai/security
- [ ] Data processing agreement (DPA) template created
- [x] **JWKS endpoint** (`/.well-known/jwks.json`) for JWT verification transparency

---

## CC3: Risk Assessment

### CC3.1 — Risk Identification
- [x] **Threat model: SQL injection** → asyncpg parameterized queries, SQLAlchemy ORM
- [x] **Threat model: JWT attacks** → RS256 asymmetric signing, alg=none blocked
- [x] **Threat model: code execution** → gVisor sandbox, 70-syscall allowlist
- [x] **Threat model: secret exposure** → env vars, API keys hashed (SHA-256)
- [x] **Threat model: rate abuse** → slowapi rate limiting, Redis token bucket
- [ ] Formal risk register document created
- [ ] Annual risk assessment process documented

### CC3.2 — Risk Mitigation
- [x] **Secret key minimum length** enforced (32+ chars validated at startup)
- [x] **Password policy** (Argon2id, min 8 chars enforced in schema)
- [x] **API key rotation** endpoint (`POST /api/v1/admin/api-keys/rotate`)
- [ ] Penetration test scheduled (annually)
- [ ] Vulnerability disclosure rewards program

---

## CC6: Logical and Physical Access Controls

### CC6.1 — Access Control
- [x] **JWT RS256** authentication (asymmetric, key in `/tmp/autofix_keys`)
- [x] **Argon2id password hashing** (64MB memory cost, 2 iterations)
- [x] **Refresh token rotation** (old token invalidated on each refresh)
- [x] **API key hashing** (SHA-256, raw key shown once, never stored)
- [x] **Role-based authorization** (`engineer` | `admin` | `owner`)
- [x] **Session revocation** (`DELETE /api/v1/admin/sessions/revoke-all`)
- [ ] MFA for admin accounts documented
- [ ] SSO integration for enterprise customers (GitHub OAuth implemented)

### CC6.2 — Network Security
- [x] **HTTPS enforced** (HSTS header in production)
- [x] **CORS configured** (allowlist in settings)
- [x] **Security headers** (X-Content-Type-Options, X-Frame-Options, Referrer-Policy)
- [x] **Sandbox network isolation** (gVisor `--network=none`)
- [ ] WAF deployment documented (Cloudflare)
- [ ] DDoS protection documented

### CC6.3 — Data Transmission Encryption
- [x] **TLS 1.3** for all API traffic (enforced by gateway)
- [x] **JWT signatures** (RS256, 2048-bit key)
- [x] **Webhook signatures** (HMAC-SHA256, `sha256=` prefix)
- [ ] Certificate rotation policy documented

### CC6.6 — Unauthorized Access Prevention
- [x] **gVisor sandbox** for code execution (kernel-level isolation)
- [x] **seccomp-bpf filter** (70-syscall allowlist in Rust extension)
- [x] **Landlock filesystem restriction** (read-only /repo, write /tmp only)
- [x] **No-new-privileges** (`--security-opt=no-new-privileges`)
- [x] **Drop all capabilities** (`--cap-drop=ALL`)
- [x] **Non-root execution** (`--user=65534:65534`)
- [x] **Memory limits** (512MB sandbox, 256MB default)
- [x] **PID limits** (64 max processes in sandbox)

---

## CC7: System Operations

### CC7.1 — System Monitoring
- [x] **Prometheus metrics** (repair latency, LLM cost, cache hit rate)
- [x] **Grafana dashboards** (pre-provisioned `pipeline.json`)
- [x] **Structlog JSON logging** (all requests, errors, repairs)
- [x] **Sentry error reporting** (configurable via `SENTRY_DSN`)
- [x] **OpenTelemetry tracing** (11 named spans, OTLP export)
- [x] **Health check endpoint** (`GET /health` with DB check)
- [x] **Deep health check** (`GET /api/v1/admin/health/deep`)
- [ ] Alerting rules configured (PagerDuty/OpsGenie)
- [ ] On-call rotation documented

### CC7.2 — Incident Response
- [ ] Incident response plan documented
- [ ] Incident severity classification (P0/P1/P2/P3)
- [ ] Post-mortem process documented
- [ ] Communication templates for customer notifications

### CC7.4 — Detection of Security Events
- [x] **Audit log** (tamper-evident hash chain, all admin actions)
- [x] **Rate limit monitoring** (`GET /api/v1/admin/rate-limits`)
- [x] **Failed auth tracking** (logged via structlog)
- [ ] SIEM integration (Splunk/Datadog)
- [ ] Anomaly detection alerts

---

## CC8: Change Management

### CC8.1 — Change Control
- [x] **GitHub Actions CI** (all changes through PR + tests)
- [x] **Automated tests** (243 unit + 124 extended = 367 total)
- [x] **Alembic migrations** (versioned, reviewable DB changes)
- [x] **Docker immutable images** (tagged by git SHA)
- [ ] Change management policy documented
- [ ] Production deployment approval process

---

## CC9: Risk Mitigation

### CC9.2 — Vendor Risk Management
- [ ] Anthropic vendor assessment (AI API provider)
- [ ] AWS/cloud provider assessment
- [ ] Stripe vendor assessment (payments)
- [ ] GitHub vendor assessment
- [ ] Subprocessor list published for GDPR compliance

---

## Availability

### A1.1 — Availability Commitments
- [x] **Health checks** on all services (postgres, redis, api, gateway)
- [x] **Celery worker** for async task processing
- [x] **Redis cache** (HA configuration for production)
- [ ] SLA defined (99.9% uptime target)
- [ ] Disaster recovery plan documented
- [ ] RTO/RPO defined

### A1.2 — Backup and Recovery
- [ ] PostgreSQL backup schedule (daily pg_dump to S3)
- [ ] Redis AOF + RDB persistence configured
- [ ] Backup restoration test quarterly
- [ ] ClickHouse backup configured

---

## Confidentiality

### C1.1 — Data Classification
- [ ] Data classification policy created
- [ ] PII data inventory documented
- [x] **Encryption at rest** (PostgreSQL encrypted volumes in production)
- [x] **Secret masking** (API keys shown once, stored as hash only)

### C1.2 — Data Deletion
- [ ] Data retention policy created (e.g., 2-year repair history)
- [ ] Right to erasure process for GDPR
- [x] **Expired token cleanup** (daily Celery task)

---

## Processing Integrity

### PI1.1 — Accuracy of Processing
- [x] **Input validation** (Pydantic schemas, field constraints)
- [x] **gVisor sandbox** (prevents untrusted code escaping)
- [x] **Loop detection** (same patch returned twice → LOOP_DETECTED)
- [x] **Validation levels** (basic/imports/tests before applying patches)
- [x] **Confidence thresholds** (auto-apply only at >= 0.95)

---

## Quick Start for SOC 2 Certification

### Recommended Tool: Vanta ($7-15K/yr)
```bash
# 1. Create Vanta account at vanta.com
# 2. Connect integrations:
#    - GitHub (monitors PR/code review)
#    - AWS/GCP (monitors infrastructure)
#    - Google Workspace (monitors access)
# 3. Complete questionnaire
# 4. Resolve findings (most above are already done)
# 5. Auditor engagement (~$10-15K for Type I)
# Timeline: 3-4 months to Type I
```

### Priority Items for Fastest Certification
1. **Write 3 policies:** Risk Assessment, Incident Response, Access Control
2. **Enable MFA** for all admin accounts (add to Google Workspace)
3. **Schedule backup testing** (2 hours of work)
4. **Publish privacy policy** (1 hour + lawyer review)
5. **Conduct penetration test** (external vendor, ~$5-10K)

---

*Last updated: April 2026 | Owner: Engineering Lead*
*Controls implemented in code are verified by `tests/run_all_tests.py` and `tests/test_extended.py`*
