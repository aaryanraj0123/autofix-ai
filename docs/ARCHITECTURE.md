# AutoFix AI v5.0 — Architecture Decision Records

## ADR-001: Confidence Gate as Central Safety Mechanism
**Status:** Accepted | **Date:** 2025-04-30

### Context
Initial versions auto-applied patches based on confidence alone. This caused trust failures when edge cases slipped through.

### Decision
All patch application goes through `ConfidenceGate` before any file is written. The gate enforces three modes: `SAFE_AUTO_APPLY`, `LLM_REVIEW`, `SUGGEST_ONLY`. LLM output is **never** auto-applied regardless of confidence score.

### Thresholds (deliberate conservatism)
- `SAFE_AUTO_APPLY`: confidence ≥ 0.97, source = rule/cache, category = dependency/env_var/syntax, org opt-in required
- `LLM_REVIEW`: confidence ≥ 0.80, LLM-generated
- `SUGGEST_ONLY`: everything else

### Consequences
- Lower auto-apply rate → fewer bad auto-fixes → higher trust
- Correct: "A wrong fix costs more than ten correct ones save"

---

## ADR-002: Five-Tier Pipeline (Cheapest-First)
**Status:** Accepted | **Date:** 2025-04-30

### Context
LLM APIs are expensive (~$0.006/call) and slow (~15s). Most Python CI failures are deterministic and repetitive.

### Decision
Process every repair through this ordered pipeline, stopping at the first tier that produces a fix:

| Tier | Source | Latency | Cost | Trust |
|------|--------|---------|------|-------|
| 1 | Rule Engine (Rust) | <5ms | $0 | Highest |
| 2 | L1 Redis Cache | <1ms | $0 | Highest |
| 3 | pgvector Second Brain | <50ms | $0 | High |
| 4 | Local LLM (Qwen-7B) | ~5-30s | $0 | Medium |
| 5 | Anthropic Claude | ~15s | ~$0.006 | Medium |

### Consequences
- 60-70% of repairs handled by tiers 1-2 at $0
- LLM is fallback, not default (this matters economically and for trust)
- Rule engine is the product moat

---

## ADR-003: Memory Curation Before Storage
**Status:** Accepted | **Date:** 2025-04-30

### Context
Early design blindly stored every successful fix in the Second Brain. This caused "memory poisoning" — bad patterns reinforced themselves.

### Decision
All writes go through `MemoryCurator` before touching the DB:
- LLM output → REVIEW (never ACCEPT without human approval)
- Reverted fix → REJECT + quarantine + admin alert
- Rule/cache hits ≥ 0.97 → ACCEPT
- Auth/DB/secrets patches → REJECT always

### Consequences
- Second Brain grows slowly but stays clean
- Revert rate > 5% triggers automatic health audit

---

## ADR-004: Fingerprinting Invariance
**Status:** Accepted | **Date:** 2025-04-30

### Context
Python tracebacks include absolute file paths, line numbers, and memory addresses — all of which change across environments and runs.

### Decision
`fingerprint_from_traceback()` produces a SHA-256 hash that is invariant to:
- File paths (`/home/user/project/` → stripped)
- Line numbers
- Memory addresses (`0xdeadbeef` → `<hex>`)
- UUIDs and timestamps

The same logical error produces the same fingerprint regardless of where it runs.

### Consequences
- Cache hits work across machines and deployments
- Second Brain generalizes across environments

---

## ADR-005: gVisor Sandbox for Code Execution
**Status:** Accepted | **Date:** 2025-04-30

### Context
AutoFix executes generated patches against actual code. This is a significant attack surface.

### Decision
All patch execution runs inside gVisor (runsc):
- `--network=none` (no outbound network)
- `--memory=512m` (bounded)
- `--pids-limit=64` (no fork bombs)
- `--cap-drop=ALL` (no capabilities)
- `--user=65534:65534` (nobody)
- `--read-only` root filesystem
- Seccomp allowlist: 70 syscalls only (see `autofix_core/src/seccomp.rs`)

### Consequences
- Even if a generated patch contains malicious code, it cannot escape the sandbox
- Adds ~100ms to repair latency (acceptable)

---

## ADR-006: Narrow Scope for Initial Release
**Status:** Accepted | **Date:** 2025-04-30

### Context
Temptation to handle all Python errors. Reality: trust depends on being right consistently.

### Decision
Initial scope covers only deterministic, mechanical failures:
- `ModuleNotFoundError` → `pip install X`
- `KeyError` on env vars → `os.environ.get()`
- `NameError` on missing imports → add import
- `RuntimeError: coroutine not awaited` → add `await`
- `SyntaxError` on trivial issues → fix colon/indent
- `ZeroDivisionError` → add guard

Everything else: `SUGGEST_ONLY` until the accuracy corpus proves higher coverage is safe.

---

## ADR-007: Evaluation Corpus from Production
**Status:** Accepted | **Date:** 2025-04-30

### Context
Synthetic benchmarks (BugsInPy, SWE-bench) don't reflect production error distribution.

### Decision
Track every fix outcome in `eval_outcomes` table:
- `GENERATED` → fix was shown
- `HUMAN_ACCEPTED` → developer applied it
- `HUMAN_REJECTED` → developer dismissed it
- `REVERTED` → applied then undone
- `DOWNSTREAM_FAIL` → caused another bug

Real accuracy = `accepted / (accepted + rejected + reverted)`.
This is the only number that matters for trust.

---

## ADR-008: Explainability Before Auto-Apply
**Status:** Accepted | **Date:** 2025-04-30

### Context
Developers need to understand WHY a fix is safe before trusting auto-apply.

### Decision
Every fix produces a `FixExplanation` with:
1. `root_cause`: what broke (plain English, not exception name)
2. `ci_headline`: one sentence for CI output
3. `pr_markdown`: full evidence block for PR comment
4. `structured`: machine-readable JSON for programmatic consumers
5. `refused_changes`: explicit list of what was NOT touched

### Consequences
- Developers can audit every auto-apply in the audit log
- Trust builds incrementally
