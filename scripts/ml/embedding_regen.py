"""
AutoFix AI v5.0 — Embedding Re-generation
Re-embed all memory entries when the embedding model changes.

Usage:
    python scripts/ml/embedding_regen.py --model=all-MiniLM-L6-v2 --dry-run
    python scripts/ml/embedding_regen.py --batch-size=100
"""
from __future__ import annotations
import argparse, asyncio, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))


async def regenerate(model_name: str, batch_size: int, dry_run: bool) -> None:
    print(f"Re-generating embeddings with {model_name} (dry_run={dry_run})")

    try:
        from app.core.database import AsyncSessionFactory
        from app.models.models import MemoryEntry
        from app.services.embedding_service import EmbeddingService
        from sqlalchemy import select, update

        embed_svc = EmbeddingService(model_name)

        async with AsyncSessionFactory() as session:
            result = await session.execute(select(MemoryEntry).limit(10000))
            entries = result.scalars().all()

        print(f"Found {len(entries)} memory entries to re-embed")
        updated = 0

        for i in range(0, len(entries), batch_size):
            batch = entries[i:i + batch_size]
            texts = [
                f"{e.error_type}: {e.error_message_template}"
                for e in batch
            ]
            embeddings = await embed_svc.embed_batch(texts)

            if not dry_run:
                async with AsyncSessionFactory() as session:
                    for entry, emb in zip(batch, embeddings):
                        entry.embedding = emb
                        session.add(entry)
                    await session.commit()

            updated += len(batch)
            print(f"  Processed {updated}/{len(entries)} entries")
            await asyncio.sleep(0.1)

        print(f"\n✓ Re-embedded {updated} entries" + (" (DRY RUN)" if dry_run else ""))

    except Exception as e:
        print(f"Error: {e}")
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="sentence-transformers/all-MiniLM-L6-v2")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    asyncio.run(regenerate(args.model, args.batch_size, args.dry_run))
