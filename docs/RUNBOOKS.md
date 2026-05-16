# AutoFix AI v5.0 — Incident Runbooks
*For every alert in `docker/prometheus/alert_rules.yml`*

---

## RUNBOOK-001: LowFixRate / CriticallyLowFixRate

**Alert:** Fix rate drops below 60% (warning) or 30% (critical)

### Diagnosis (2 minutes)
```bash
# Check tier distribution
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/analytics?days=1" | jq '.tier_distribution'

# Check top error types
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/analytics?days=1" | jq '.top_errors[:5]'

# Check rule engine hit count
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/rules" | jq '[.items[] | {id, hit_count}] | sort_by(-.hit_count)[:5]'
```

### Resolution
1. **New error category dominating?** → Run `scripts/ml/cluster_errors.py --days=1`
2. **LLM fallback rate high?** → Check local LLM health: `GET /api/v1/admin/health/deep`
3. **Rule engine patterns stale?** → Review `scripts/ml/cluster_errors.py` output, add new YAML rules
4. **pgvector ANN slow?** → Check index: `SELECT COUNT(*) FROM memory_entries;` — if >1M, rebuild HNSW index

---

## RUNBOOK-002: HighLLMCostRate / CriticalLLMCost

**Alert:** LLM spending > $10/hr (warning) or $50/hr (critical)

### Diagnosis
```bash
# Cost breakdown by layer
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/analytics/cost?days=1" | jq '.by_day_and_layer'

# Check which org is driving costs
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/admin/stats" | jq '.cost'
```

### Resolution
1. **Runaway org?** → Check org usage in admin dashboard, apply rate limit
2. **Local LLM down?** → Requests falling through to Anthropic. Restart llamacpp service: `docker compose restart llamacpp`
3. **Rule engine coverage gap?** → Same as RUNBOOK-001
4. **Emergency:** Disable Anthropic fallback: set `ANTHROPIC_API_KEY=""` and restart API

---

## RUNBOOK-003: HighRevertRate (Memory Poisoning Risk)

**Alert:** Revert rate > 5% of actioned fixes

### THIS IS THE MOST CRITICAL ALERT

### Diagnosis
```bash
# Find recently reverted sessions
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/admin/audit?action=PATCH_REVERTED&limit=20" | jq '.entries'

# Run memory health audit
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/admin/memory/audit"
```

### Resolution
1. **Identify the bad fingerprint(s)** — all reverts cluster on same error type?
2. **Quarantine affected entries:**
   ```bash
   curl -X DELETE -H "Authorization: Bearer $TOKEN" \
     "$API_URL/api/v1/admin/memory/$ENTRY_ID"
   ```
3. **Flush cache for affected fingerprints:**
   ```bash
   curl -X DELETE -H "Authorization: Bearer $TOKEN" \
     "$API_URL/api/v1/admin/cache/flush"
   ```
4. **Check if bad pattern came from LLM without approval** — if so, review curator settings
5. **Post-mortem:** What error category did the reverts cluster on? Add to `NEVER_AUTO_APPLY_CATEGORIES`.

---

## RUNBOOK-004: APIDown / DatabaseDown / RedisDown

**Alert:** Service health check fails for >1 minute

### Diagnosis
```bash
# Check Docker services
docker compose ps

# Check API logs
docker compose logs --tail=50 api

# Check DB
docker compose exec postgres pg_isready

# Check Redis
docker compose exec redis redis-cli ping
```

### Resolution by service:

**API down:**
```bash
docker compose restart api
# If still down: check for OOM killer (dmesg | grep -i oom)
```

**PostgreSQL down:**
```bash
docker compose restart postgres
# Check data dir: docker compose exec postgres ls /var/lib/postgresql/data
```

**Redis down:**
```bash
docker compose restart redis
# The system degrades gracefully: rate limiting disabled, cache cold
# API continues serving from DB
```

---

## RUNBOOK-005: SlowRepairLatency

**Alert:** P95 repair latency > 30s

### Diagnosis
```bash
# Check which tier is slow
curl -H "Authorization: Bearer $TOKEN" \
  "$API_URL/api/v1/analytics?days=1" | jq '.latency_ms'

# Check DB query times
docker compose exec postgres psql -U autofix -c \
  "SELECT query, mean_exec_time FROM pg_stat_statements ORDER BY mean_exec_time DESC LIMIT 10;"

# Check local LLM
curl http://localhost:8081/health
```

### Resolution
1. **LLM timeout?** → Restart llamacpp, check GPU memory
2. **DB slow queries?** → Check for missing indexes, run ANALYZE
3. **pgvector slow?** → HNSW index may need rebuild after large inserts
4. **Redis slow?** → Check memory usage, consider MEMORY PURGE

---

## RUNBOOK-006: TooManyActiveSSE

**Alert:** Active SSE connections > 500

### Diagnosis
```bash
# Check SSE connections in Go gateway
curl http://localhost:9091/metrics | grep sse_connections
```

### Resolution
1. **Normal traffic spike?** → Scale Go gateway horizontally
2. **Clients not closing connections?** → Check client code for EventSource cleanup
3. **Zombie connections?** → Restart gateway (will cleanly close all connections)

---

## POST-MORTEM TEMPLATE

```markdown
## Incident: [Title]
**Date:** YYYY-MM-DD HH:MM UTC
**Severity:** P1/P2/P3
**Duration:** X hours Y minutes

### What happened
[Brief description]

### Root cause
[Technical root cause]

### Impact
[Users affected, fixes missed, cost incurred]

### Timeline
- HH:MM UTC — Alert fired
- HH:MM UTC — On-call paged
- HH:MM UTC — Root cause identified
- HH:MM UTC — Fix deployed
- HH:MM UTC — All clear

### What went well
- 

### What could be improved
- 

### Action items
- [ ] [Owner] [Due date] [Action]
```
