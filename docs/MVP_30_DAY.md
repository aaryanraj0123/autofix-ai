# AutoFix AI — 30-Day MVP Plan
*The product that earns revenue is the one that fixes the same few CI failures extremely well.*

---

## North Star
**"Fix failed builds before a human opens the laptop."**

Not: "AI coding assistant." Not: "autonomous code fixing." Not: "replace engineers."
Just: fix the boring, repetitive CI failures that cost teams 30-60 minutes every week.

---

## Week 1 — GitHub Action that actually works

### Day 1-2: Core action
- [ ] Finish `github-action/action.yml` entrypoint script
- [ ] Test against real Python repo with intentional ModuleNotFoundError
- [ ] Verify PR comment posts correctly (update, not spam)
- [ ] Verify `step_summary` shows in Actions UI
- [ ] Handle the 3 guaranteed scenarios: dependency, env_var, missing await

### Day 3-4: Rule engine coverage
Run rule engine against the 20 most common Python CI failures:
```bash
# Audit: which failures does our rule engine cover?
python scripts/demo/demo_flow.py --all
```

- [ ] Verify RULE-001 → RULE-015 cover the top 15 error types
- [ ] Add rules for: `pytest fixture not found`, `requirements mismatch`, `ruff --check`
- [ ] Target: 65%+ hit rate on the test corpus

### Day 5: Confidence gate hardening
- [ ] End-to-end test: ModuleNotFoundError → RULE-001 → auto-apply mode decision
- [ ] Manual test: does the PR comment look right? Would I trust this as a developer?
- [ ] Safety test: submit a semantic error → verify it's marked out-of-scope

**Week 1 exit criteria:** GitHub Action posts a useful PR comment on a real repo's failed build.

---

## Week 2 — First real installation

### Day 8-9: Install experience
- [ ] `autofix-init` generates `.autofix.yaml` with sensible defaults
- [ ] GitHub App setup docs (5-minute install)
- [ ] README "Quick Start" takes < 10 minutes end-to-end
- [ ] `autofix-scan` CLI works against a real Python repo

### Day 10-11: Find first customer
Target profile:
- SaaS startup, 3-15 engineers
- Python backend (FastAPI, Django, Flask)
- Using GitHub Actions already
- CI fails at least 3-5 times/week on boring errors
- Technical cofounder who feels the pain personally

**Outreach approach:**
```
Subject: We auto-fix your ModuleNotFoundError in CI

Hey [name],

I saw [company]'s Python repo. Noticed you've had [N] CI failures
recently. AutoFix AI automatically fixes ModuleNotFoundError,
KeyError on env vars, and coroutine-not-awaited errors in your
GitHub Actions pipeline.

It's $29/month. 5-minute setup. 50 free fixes to start.
Happy to set it up together on a call this week.
```

### Day 12-14: First install
- [ ] Install on customer's repo (pair with them)
- [ ] Watch first real repair happen
- [ ] Get verbal feedback within 48 hours

**Week 2 exit criteria:** One paying pilot customer (even $0 for the first month).

---

## Week 3 — Make it trustworthy

### Day 15-16: Feedback loop
- [ ] User can mark fix as accepted/rejected via PR comment reaction or link
- [ ] Rejected fixes increment failure_count (confidence drops)
- [ ] Revert signal triggers quarantine (memory curator)
- [ ] Admin sees revert rate in dashboard

### Day 17-18: Evaluation corpus baseline
- [ ] Set up `eval_outcomes` tracking in prod
- [ ] Measure: how many of our suggestions are being applied vs ignored?
- [ ] Target: >70% acceptance rate within the in-scope categories

### Day 19-21: Fix what's wrong
- [ ] Whatever the customer is complaining about
- [ ] If acceptance rate < 70%: add more rules, don't touch LLM
- [ ] If a repair is consistently rejected: add to NEVER_AUTO_APPLY_CATEGORIES

**Week 3 exit criteria:** Acceptance rate > 70%, zero reverts.

---

## Week 4 — Second customer + pricing

### Day 22-24: Productize the install
- [ ] GitHub Marketplace listing (draft)
- [ ] Stripe billing wired for $29/month/repo
- [ ] 50 free fixes in trial (UsageMeter)
- [ ] Auto-email when trial is 80% used

### Day 25-26: Second customer
Same profile as first. Aim for:
- Different tech stack variation (Django vs FastAPI)
- Test that rules generalize

### Day 27-28: Metrics baseline
Measure everything that matters:
| Metric | Target |
|--------|--------|
| CI failures repaired | N per week |
| Acceptance rate | > 70% |
| Revert rate | < 2% |
| Rule engine hit rate | > 60% |
| LLM fallback rate | < 15% |
| Avg repair time | < 5ms for rule hits |
| Cost per repair | < $0.001 avg |

### Day 29-30: What's next
**Only expand scope if:**
1. Acceptance rate is > 80% for current categories
2. Zero reverts in 30 days
3. Two paying customers who asked for more

**Next scope expansion order (by confidence):**
1. `pytest fixture not found` → conftest.py patterns
2. `ruff --check failures` → direct ruff --fix
3. `black --check failures` → direct black formatting
4. `requirements.txt version conflict` → pip-compile or version bump

**Do NOT expand to:**
- Semantic errors
- TypeScript (start Python only)
- Architecture changes
- Multi-file refactors

---

## First Paid Offer

**Price:** $29/month/repo (or $49/month for up to 5 repos)
**Trial:** 50 free repairs (no credit card for first month)
**Features in v1:**
- GitHub App install (5 minutes)
- PR comment with fix suggestion
- Rule engine (15+ patterns, $0 per fix)
- Local LLM fallback ($0, but slower)
- Audit log (every repair traceable)
- Feedback loop (accept/reject)
- `.autofix.yaml` config

**Features NOT in v1 (say no clearly):**
- Auto-apply without human confirmation (by default)
- TypeScript support
- Semantic error fixing
- Dashboard
- SSO
- Custom rules (v2)

---

## First Customer Targeting

### Where to find them
1. **r/Python** — Post "We auto-fix your Python CI failures, looking for beta users"
2. **Linear Devs Slack** — Engineering teams channel
3. **Y Combinator Startup Directory** — Find recent batches with Python backends
4. **GitHub Search** — `path:.github/workflows language:python "ModuleNotFoundError"` → find repos that already have this problem documented

### The pitch
```
Subject: Your CI breaks on the same errors every week

We saw [X] recent CI failures in your repo's logs.
3 of them were ModuleNotFoundError. We fix those automatically.

AutoFix AI posts a patch suggestion to the failing PR,
marks it "rule engine hit" with $0 LLM cost, and explains
why it's safe to apply.

Setup is 5 minutes. First 50 fixes are free.
Want to try it on [specific repo]?
```

### Qualifying questions (ask on call)
1. How many CI failures do you see per week?
2. What percentage are the same types of errors?
3. Who is the first person paged when CI fails at night?
4. Would you be comfortable with a suggested patch in a PR (not auto-applied)?

If they answer 1 >= 5, 2 >= 50%, 3 = "someone on my team," 4 = "yes" → they're your customer.

---

## What Success Looks Like at 30 Days
- 2 paying customers at $29/month = $58 MRR
- 10 pilot users (freemium)
- Acceptance rate > 70%
- Zero reverts
- Product fixes the same 5 errors extremely reliably
- You know exactly what the next 5 categories to add are

**That is a real product. Not a demo. Not a prototype. A product.**
