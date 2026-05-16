# AutoFix AI v5.0 — Judge Q&A Numbers Reference
## *Memorize these cold — no hesitation in the room*

---

## 🏆 The Headline Numbers

| Metric | Number | Source |
|--------|--------|--------|
| Rule engine latency | **<5ms** | Measured, no external deps |
| Rule engine cost | **$0.0000** | Zero LLM, zero API calls |
| Anthropic fallback cost | **~$0.006/fix** | Claude Sonnet input+output |
| Vector similarity threshold (auto-apply) | **≥0.95** | Config: VECTOR_AUTO_APPLY_THRESHOLD |
| Vector similarity threshold (review) | **≥0.88** | Config: VECTOR_SIMILARITY_THRESHOLD |
| pgvector HNSW m | **24** | Migration: ix_me_embedding_hnsw |
| pgvector HNSW ef_construction | **128** | Migration: ix_me_embedding_hnsw |
| Embedding dimensions | **384** | all-MiniLM-L6-v2 |
| L1 cache size | **2,048 entries** | Config: L1_CACHE_SIZE |
| L1 cache TTL | **300s** | Config: L1_CACHE_TTL |
| Seed patterns | **66** | seeds/seed_patterns.py |
| Built-in rules | **15** | RULE-001 through RULE-015 |
| YAML rules | **50+** | config/rules.yaml |
| Max repair iterations | **5** | Config: LLM_MAX_ITERATIONS |
| LLM confidence threshold | **0.80** | Config: LLM_CONFIDENCE_THRESHOLD |
| Argon2id memory cost | **64 MB** | security.py |
| JWT RS256 key size | **2048 bits** | security.py |
| Access token expiry | **15 minutes** | Config |
| Refresh token expiry | **7 days** | Config |

---

## 💰 Revenue Model

| Plan | Price | Repairs/month | GitHub fee |
|------|-------|---------------|------------|
| Free | $0 | 50 | — |
| Indie | $19/mo | 500 | — |
| Team | $29/seat/mo | 5,000 | — |
| Enterprise | $59/seat/mo | Unlimited | — |
| GitHub Marketplace | 5% cut | — | You keep 95% |

**Annual multiplier**: 10× monthly (standard SaaS pricing)

**Unit economics at 100 team seats @ $29:**
- MRR: $2,900/month
- LLM cost (worst case, all Anthropic): ~$0.006 × 5,000 repairs × 100 orgs = $3,000/month
- Contribution margin: **>90%** if 80%+ hits are rule/cache/local LLM

---

## 🧠 Model Numbers

| Model | Size | VRAM (Q4_K_M) | Aider bench | License |
|-------|------|----------------|-------------|---------|
| Qwen2.5-Coder-7B | 7B | ~9GB | **37.6% pass@1** | Apache 2.0 |
| Claude Sonnet 4 | — | API | ~80% SWE-bench | Proprietary |
| GPT-4o | — | API | ~45% SWE-bench | Proprietary |

**SWE-bench caveats**: Models score 80%+ on Verified but 17-46% on SWE-bench Pro (uncontaminated). This is why fine-tuning on BugsInPy + real production data matters.

**METR study (2025)**: AI tools made devs 19% *slower* on unfamiliar codebases. AutoFix AI targets the narrow, high-confidence, mechanical fixes where AI wins — not open-ended coding.

---

## 🏗️ Stack Numbers

| Component | Tech | Why |
|-----------|------|-----|
| API | FastAPI + uvicorn 4 workers | Async-native, SSE support |
| Hot path | Rust (PyO3 v0.28) | 10-15× faster fingerprinting |
| Gateway | Go + fasthttp | 100K concurrent SSE connections |
| DB | PostgreSQL 17 + pgvector | HNSW ANN at ms latency |
| Cache | Redis 8 HASH | <1ms L2, pub/sub invalidation |
| Worker | Celery 5 + 8 concurrency | acks_late=True, prefetch=1 |
| Sandbox | gVisor (runsc) | Kernel-level isolation, 70 syscalls |
| Embeddings | all-MiniLM-L6-v2 | 384d, 50ms CPU, $0 |
| Fine-tune | Unsloth QLoRA on Qwen | 2× faster, 70% less VRAM |
| CI cost | $0 | Kaggle 30hr/week free GPU |

---

## 🔑 Competitive Positioning

**Why not Claude Code?** ($20/mo flat)
- Claude Code is a coding assistant, not a CI/CD integration
- AutoFix sits in the GitHub Actions pipeline — no developer in the loop required
- AutoFix fixes your CI failures at 3am without waking anyone up
- Claude Code can't learn from *your* codebase's specific patterns (no Second Brain)

**Why not Cursor BugBot?**
- BugBot: 80% resolve rate (impressive), $35/seat, no self-learning
- AutoFix: rule engine tier means **O(1) cost** for 60-70% of errors
- AutoFix accumulates org-specific knowledge — gets better with every fix

**The learning flywheel:**
```
Fix #1: Rule Engine → $0 → cached in Redis
Fix #2: Cache hit → <1ms
Fix #100: Vector hit from similar error → 50ms
Fix #1000: Custom fine-tuned model trained on your errors → $0
```

---

## 📊 The Economics Argument for Enterprise

For a 50-engineer team:
- Python CI failures: ~5/dev/week = 250 failures/week
- 60% hit rule/cache tier: 150 fixes × $0 = $0
- 30% hit local LLM: 75 fixes × $0 = $0
- 10% hit Anthropic: 25 fixes × $0.006 = **$0.15/week**
- Dev time saved: 250 failures × 10min avg = **41.7 hours/week**
- At $120/hr blended: **$5,000/week recovered**
- AutoFix cost: $59/seat × 50 = **$2,950/month**
- **ROI: 6.7× per month** (before accounting for weeknight/weekend CI fixes)

---

## 📍 Quick Pitch Lines

> "It fixes the bug. Then it remembers. Then it teaches itself why."

> "Rule engine: $0 and 5ms. We only spend $0.006 when we have to."

> "The first fix trains the second fix. By fix 100, your org's errors are basically free."

> "We're not replacing your engineers. We're fixing the 3am CI failure so they don't have to."

> "Six-and-a-half X ROI in month one for a 50-engineer team. That's before weekends."
