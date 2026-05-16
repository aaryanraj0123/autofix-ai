# AutoFix AI

**Fix failed Python builds before a human opens the laptop.**

AutoFix AI watches your GitHub Actions CI, identifies repetitive Python failures, and posts a patch suggestion to the failing PR — within seconds of the build breaking.

Not: "AI coding assistant." Not: "autonomous code fixing."  
Just: fix the boring, repetitive CI failures that cost your team 30–60 minutes every week.

---

## What it fixes (v1 scope — Python only)

| Error Type | Example | Confidence | Cost |
|-----------|---------|-----------|------|
| Missing package | `ModuleNotFoundError: No module named 'sqlalchemy'` | 100% | $0 |
| Missing env var | `KeyError: 'DATABASE_URL'` | 95% | $0 |
| Coroutine not awaited | `RuntimeError: coroutine 'fetch' was never awaited` | 95% | $0 |
| Zero division | `ZeroDivisionError: division by zero` | 88% | $0 |
| Missing self | `TypeError: method() takes 0 args but 1 was given` | 95% | $0 |

**Rule engine first.** LLM is last resort. 60–70% of fixes cost $0 and take < 5ms.

## What it does NOT fix (v1)
- Semantic logic errors / architecture / refactors
- Database migrations / auth code / security code
- TypeScript/JavaScript (v2)
- "Any Python error" — that is how you lose trust

## Quick Start

```yaml
# .github/workflows/ci.yml
jobs:
  autofix:
    needs: test
    if: failure()
    steps:
      - uses: autofix-ai/autofix-action@v1
        with:
          api-key: ${{ secrets.AUTOFIX_API_KEY }}
```

## Demo

```bash
python scripts/demo/demo_flow.py --quiet
```

```
  ✅ Missing package   fixed   $0.00   1.5ms
  ✅ Missing env var   fixed   $0.00   0.6ms
  ✅ Forgotten await   fixed   $0.00   0.5ms
  Key insight: Every fix cost $0 and took < 5ms. LLM was never called.
```

## Safety
- LLM output is NEVER auto-applied (suggest-only always)
- Auto-apply requires 97%+ confidence + org opt-in + trivial patch
- Reverted fixes trigger quarantine — bad patterns don't reinforce
- gVisor sandbox — generated code never escapes the container

## Pricing
| Plan | Fixes/month | Price |
|------|-------------|-------|
| Free | 50 | $0 |
| Indie | 500 | $19/month |
| Team | 5,000 | $29/seat/month |

## Tests
```bash
python tests/run_master.py  # → 458/458 passed
```

## Docs
- [30-Day MVP Plan](docs/MVP_30_DAY.md) — exact ship plan and first customer targeting
- [Architecture](docs/ARCHITECTURE.md) — decision records
- [Deployment](docs/DEPLOYMENT.md) — production guide
- [Pitch Numbers](docs/PITCH_NUMBERS.md) — pre-memorized for sales

---
*The product that earns revenue is the one that fixes the same few CI failures extremely well.*
# autofix-ai
