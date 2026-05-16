"""002 add api_key_hash unique index

Revision ID: 002
Revises: 001
Create Date: 2026-05-16

FIX: api_key_hash column on organizations had no index.
The dependency.py fix (O(1) hash lookup) requires this index to actually be fast.
Without it, the SELECT WHERE api_key_hash = $1 does a full table scan.
"""
from __future__ import annotations
from alembic import op

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # FIX: unique index on api_key_hash — enables O(1) API key lookup
    # and prevents (however unlikely) hash collisions from granting wrong access
    op.create_index(
        "ix_organizations_api_key_hash",
        "organizations",
        ["api_key_hash"],
        unique=True,
        postgresql_where="api_key_hash IS NOT NULL",  # partial index, NULL orgs excluded
    )
    # Convenience indexes for common query patterns
    op.create_index("ix_organizations_plan", "organizations", ["plan"])
    op.create_index("ix_organizations_is_active", "organizations", ["is_active"])


def downgrade() -> None:
    op.drop_index("ix_organizations_api_key_hash", table_name="organizations")
    op.drop_index("ix_organizations_plan", table_name="organizations")
    op.drop_index("ix_organizations_is_active", table_name="organizations")
