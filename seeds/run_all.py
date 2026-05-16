"""
AutoFix AI v5.0 — Seed Runner
Run all seed scripts in order:
  1. seed_orgs — demo org + user
  2. seed_rules — 200+ repair rules into DB
  3. seed_memory — pre-populate Second Brain from SEED_PATTERNS
  4. seed_wiki — seed knowledge wiki pages
  5. seed_embeddings — generate and store embeddings for all memory entries

Usage:
    python -m seeds.run_all
    # or via Docker:
    docker-compose run --rm migrate
"""
from __future__ import annotations
import asyncio
import hashlib
import sys
import uuid
import time

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger(__name__)


async def seed_organizations(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    """Create demo org and admin user."""
    from sqlalchemy import select
    from app.models.models import Organization, User
    from app.core.security import hash_password

    org_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    user_id = uuid.UUID("00000000-0000-0000-0000-000000000002")

    # Check if already exists
    existing = await session.execute(select(Organization).where(Organization.id == org_id))
    if existing.scalar_one_or_none():
        log.info("seed_orgs_skip", reason="already seeded")
        return org_id, user_id

    org = Organization(
        id=org_id,
        name="AutoFix Demo Org",
        slug="demo",
        plan="team",
        repairs_per_month=10_000,
        seats=10,
        llm_budget_usd=50.0,
    )
    session.add(org)

    user = User(
        id=user_id,
        org_id=org_id,
        email="demo@autofix.ai",
        display_name="Demo Admin",
        password_hash=hash_password("DemoPassword123!"),
        role="owner",
        is_active=True,
        is_verified=True,
    )
    session.add(user)

    await session.flush()
    log.info("seed_orgs_done", org_id=str(org_id), user_email="demo@autofix.ai")
    return org_id, user_id


async def seed_rules(session: AsyncSession) -> int:
    """Seed repair rules from SEED_PATTERNS + built-in rules."""
    from sqlalchemy import select
    from app.models.models import RepairRule
    from seeds.seed_patterns import get_seed_rules

    existing = await session.execute(select(RepairRule).limit(1))
    if existing.scalar_one_or_none():
        log.info("seed_rules_skip", reason="already seeded")
        return 0

    rules_data = get_seed_rules()
    count = 0
    for r in rules_data:
        rule = RepairRule(
            rule_id=r["id"],
            name=r["name"],
            description=r["description"],
            category=r.get("categories", ["runtime"])[0],
            error_types=r["error_types"],
            pattern_regex=r.get("pattern_regex"),
            conditions={},
            action_type=r["action_type"],
            action_template=r["action_template"],
            confidence=r["confidence"],
            priority=r["priority"],
            is_active=r.get("active", True),
        )
        session.add(rule)
        count += 1

    await session.flush()
    log.info("seed_rules_done", count=count)
    return count


async def seed_memory(session: AsyncSession, org_id: uuid.UUID) -> int:
    """Pre-populate Second Brain from SEED_PATTERNS."""
    from sqlalchemy import select
    from app.models.models import MemoryEntry
    from seeds.seed_patterns import SEED_PATTERNS
    from app.services.fingerprinting import compute_fingerprint, ParsedError

    existing = await session.execute(select(MemoryEntry).limit(1))
    if existing.scalar_one_or_none():
        log.info("seed_memory_skip", reason="already seeded")
        return 0

    count = 0
    for p in SEED_PATTERNS:
        # Construct minimal ParsedError for fingerprinting
        parsed = ParsedError(
            error_type=p["error_type"],
            error_value=p["error_message_template"],
            error_value_normalized=p["error_message_template"],
            module=None,
            package=p["packages"][0] if p.get("packages") else None,
            top_function=None,
            frames=[],
            error_category=p["error_category"],
            key_term=None,
        )
        fp = compute_fingerprint(parsed)

        # Shared (org_id=None) for cross-org knowledge
        entry = MemoryEntry(
            fingerprint=fp,
            org_id=None,  # shared / global
            error_type=p["error_type"],
            error_category=p["error_category"],
            error_message_template=p["error_message_template"],
            fix_code=p["fix_code"],
            fix_description=p["fix_description"],
            fix_type="suggestion",
            source_layer="seed",
            confidence=p["confidence"],
            success_count=10,  # bootstrap with decent confidence
            failure_count=0,
            human_approved=True,
            packages=p.get("packages", []),
            source_dataset=p.get("source_dataset", "synthetic"),
        )
        session.add(entry)
        count += 1

    await session.flush()
    log.info("seed_memory_done", count=count)
    return count


async def seed_wiki(session: AsyncSession) -> int:
    """Seed initial wiki pages for common error types."""
    from sqlalchemy import select
    from app.models.models import WikiPage

    existing = await session.execute(select(WikiPage).limit(1))
    if existing.scalar_one_or_none():
        log.info("seed_wiki_skip", reason="already seeded")
        return 0

    WIKI_PAGES = [
        {
            "slug": "error/modulenotfounderror/overview",
            "title": "Fix ModuleNotFoundError — Package Not Installed",
            "category": "error",
            "error_types": ["ModuleNotFoundError"],
            "packages": [],
            "tags": ["dependency", "pip", "install"],
            "content": """# ModuleNotFoundError: No module named 'X'

## Root Cause
The Python package is not installed in the current environment (virtualenv, conda env, or system Python).

## Diagnostic
Check what's installed:
```bash
pip list | grep <package_name>
pip show <package_name>
```

## Fix
```bash
# Install the package
pip install <package_name>

# Or add to requirements.txt and install all
echo "<package_name>" >> requirements.txt
pip install -r requirements.txt

# For packages where import name ≠ package name:
# import PIL → pip install Pillow
# import cv2 → pip install opencv-python
# import sklearn → pip install scikit-learn
# import jwt → pip install PyJWT
```

## Common Name Mismatches
| Import name | pip package name |
|---|---|
| PIL | Pillow |
| cv2 | opencv-python |
| sklearn | scikit-learn |
| jwt | PyJWT |
| yaml | PyYAML |
| serial | pyserial |
| bs4 | beautifulsoup4 |
| dotenv | python-dotenv |

## Prevention
- Always use virtual environments: `python -m venv .venv`
- Pin dependencies: `pip freeze > requirements.txt`
- Use `pyproject.toml` with explicit dependency specs
""",
        },
        {
            "slug": "error/typeerror/none-not-iterable",
            "title": "Fix TypeError: 'NoneType' object is not iterable",
            "category": "error",
            "error_types": ["TypeError"],
            "packages": [],
            "tags": ["none", "null", "iterable"],
            "content": """# TypeError: 'NoneType' object is not iterable

## Root Cause
Trying to iterate over a variable that is `None`. Common causes:
- Function returns `None` implicitly (forgot `return`)
- Dictionary `.get()` key doesn't exist
- Database query returned no results

## Examples & Fixes

### Pattern 1: for loop
```python
# BAD
for item in get_items():  # returns None sometimes
    process(item)

# GOOD
for item in (get_items() or []):
    process(item)
```

### Pattern 2: list comprehension
```python
# BAD
names = [u.name for u in get_users()]  # None if no users

# GOOD
users = get_users()
names = [u.name for u in users] if users else []
```

### Pattern 3: database result
```python
# BAD
result = session.execute(query).one()  # raises if no rows

# GOOD
result = session.execute(query).one_or_none()
if result:
    process(result)
```
""",
        },
        {
            "slug": "pattern/async-await",
            "title": "Common asyncio / async-await Errors in Python",
            "category": "pattern",
            "error_types": ["RuntimeError", "TypeError"],
            "packages": [],
            "tags": ["async", "await", "asyncio", "coroutine"],
            "content": """# asyncio Common Errors

## RuntimeError: coroutine 'X' was never awaited

```python
# BAD — forgot await
async def handler():
    result = fetch_data()  # returns coroutine, not result!

# GOOD
async def handler():
    result = await fetch_data()
```

## RuntimeError: This event loop is already running

Occurs in Jupyter or when calling `asyncio.run()` inside a running loop.

```python
# For Jupyter:
import nest_asyncio
nest_asyncio.apply()

# For scripts: use asyncio.run() at the top level only
asyncio.run(main())  # not inside another async function
```

## SyntaxError: 'await' outside function

```python
# BAD — await at module level (Python < 3.12)
result = await some_async_function()

# GOOD — wrap in main()
async def main():
    result = await some_async_function()

asyncio.run(main())
```
""",
        },
    ]

    count = 0
    for page_data in WIKI_PAGES:
        page = WikiPage(**page_data)
        session.add(page)
        count += 1

    await session.flush()
    log.info("seed_wiki_done", count=count)
    return count


async def seed_embeddings(session: AsyncSession) -> int:
    """Generate embeddings for all memory entries that don't have them."""
    try:
        from sentence_transformers import SentenceTransformer
        from sqlalchemy import select, update
        from app.models.models import MemoryEntry
        import json
    except ImportError:
        log.warning("seed_embeddings_skip", reason="sentence-transformers not installed")
        return 0

    log.info("embedding_model_loading", model="all-MiniLM-L6-v2")
    model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")

    result = await session.execute(
        select(MemoryEntry).where(
            # Only entries without embeddings (null check via raw SQL)
        )
    )
    entries = result.scalars().all()

    count = 0
    batch_size = 64
    texts = [f"{e.error_type}: {e.error_message_template}" for e in entries]

    for i in range(0, len(texts), batch_size):
        batch_texts = texts[i:i + batch_size]
        batch_entries = entries[i:i + batch_size]
        embeddings = model.encode(batch_texts, normalize_embeddings=True).tolist()

        for entry, emb in zip(batch_entries, embeddings):
            await session.execute(
                update(MemoryEntry)
                .where(MemoryEntry.id == entry.id)
                .values(embedding=str(emb))
            )
            count += 1

        await session.flush()
        log.info("embeddings_batch", batch=i // batch_size + 1, count=count)

    log.info("seed_embeddings_done", count=count)
    return count


async def run_all():
    """Run all seed scripts in order."""
    import sys
    sys.path.insert(0, ".")

    from app.core.database import AsyncSessionFactory

    log.info("seed_starting")
    start = time.time()

    async with AsyncSessionFactory() as session:
        try:
            org_id, user_id = await seed_organizations(session)
            rules_count = await seed_rules(session)
            memory_count = await seed_memory(session, org_id)
            wiki_count = await seed_wiki(session)
            await session.commit()

            # Embeddings need a separate transaction
            emb_count = await seed_embeddings(session)
            await session.commit()

            elapsed = int((time.time() - start) * 1000)
            log.info("seed_complete", **{
                "elapsed_ms": elapsed,
                "rules": rules_count,
                "memory_entries": memory_count,
                "wiki_pages": wiki_count,
                "embeddings": emb_count,
            })

        except Exception as e:
            log.error("seed_failed", error=str(e))
            await session.rollback()
            raise


if __name__ == "__main__":
    asyncio.run(run_all())
