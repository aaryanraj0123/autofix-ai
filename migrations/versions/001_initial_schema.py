"""001 initial schema

Revision ID: 001
Revises:
Create Date: 2026-04-30
"""
from __future__ import annotations
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── pgvector extension ─────────────────────────────────────────────────
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")  # for LIKE search

    # ── organizations ─────────────────────────────────────────────────────
    op.create_table(
        "organizations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False, unique=True),
        sa.Column("plan", sa.String(32), nullable=False, server_default="free"),
        sa.Column("stripe_customer_id", sa.String(255)),
        sa.Column("stripe_subscription_id", sa.String(255)),
        sa.Column("repairs_per_month", sa.Integer, server_default="50"),
        sa.Column("seats", sa.Integer, server_default="1"),
        sa.Column("llm_budget_usd", sa.Float, server_default="5.0"),
        sa.Column("github_installation_id", sa.BigInteger),
        sa.Column("github_org_name", sa.String(255)),
        sa.Column("settings", JSONB, server_default="{}"),
        sa.Column("api_key_hash", sa.String(64)),
        sa.Column("is_active", sa.Boolean, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_orgs_slug", "organizations", ["slug"])

    # ── users ─────────────────────────────────────────────────────────────
    op.create_table(
        "users",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("display_name", sa.String(255)),
        sa.Column("password_hash", sa.String(255)),
        sa.Column("github_user_id", sa.BigInteger, unique=True),
        sa.Column("github_username", sa.String(255)),
        sa.Column("role", sa.String(32), nullable=False, server_default="engineer"),
        sa.Column("is_active", sa.Boolean, server_default="true"),
        sa.Column("is_verified", sa.Boolean, server_default="false"),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_users_org_id", "users", ["org_id"])
    op.create_index("ix_users_email", "users", ["email"])

    # ── refresh_tokens ────────────────────────────────────────────────────
    op.create_table(
        "refresh_tokens",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_revoked", sa.Boolean, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_rt_expires_at", "refresh_tokens", ["expires_at"])

    # ── repair_sessions ───────────────────────────────────────────────────
    op.create_table(
        "repair_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE")),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("fingerprint", sa.String(64), nullable=False, index=True),
        sa.Column("error_type", sa.String(255), nullable=False),
        sa.Column("error_message", sa.Text, nullable=False),
        sa.Column("traceback_raw", sa.Text, nullable=False),
        sa.Column("traceback_normalized", sa.Text, nullable=False),
        sa.Column("repo_path", sa.String(1024)),
        sa.Column("repo_url", sa.String(1024)),
        sa.Column("commit_sha", sa.String(40)),
        sa.Column("branch", sa.String(255)),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("source_layer", sa.String(32)),
        sa.Column("final_patch", sa.Text),
        sa.Column("final_patch_hash", sa.String(64)),
        sa.Column("confidence", sa.Numeric(5, 4)),
        sa.Column("iterations", sa.Integer, server_default="0"),
        sa.Column("llm_cost_usd", sa.Numeric(10, 6), server_default="0.0"),
        sa.Column("llm_input_tokens", sa.Integer, server_default="0"),
        sa.Column("llm_output_tokens", sa.Integer, server_default="0"),
        sa.Column("total_elapsed_ms", sa.Integer),
        sa.Column("error_signature", JSONB, server_default="{}"),
        sa.Column("explainability", JSONB, server_default="{}"),
        sa.Column("validation_result", JSONB, server_default="{}"),
        sa.Column("wiki_pages_used", JSONB, server_default="[]"),
        sa.Column("github_pr_number", sa.Integer),
        sa.Column("github_repo", sa.String(512)),
        sa.Column("github_run_id", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), index=True),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_rs_org_id", "repair_sessions", ["org_id"])
    op.create_index("ix_rs_status", "repair_sessions", ["status"])
    op.create_index("ix_rs_error_type", "repair_sessions", ["error_type"])
    op.create_index("ix_rs_error_sig_gin", "repair_sessions", ["error_signature"], postgresql_using="gin")

    # ── repair_attempts ───────────────────────────────────────────────────
    op.create_table(
        "repair_attempts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("repair_sessions.id", ondelete="CASCADE")),
        sa.Column("iteration", sa.Integer, nullable=False),
        sa.Column("layer_used", sa.String(32), nullable=False),
        sa.Column("patch_generated", sa.Text),
        sa.Column("patch_hash", sa.String(64)),
        sa.Column("validation_passed", sa.Boolean),
        sa.Column("failure_reason", sa.Text),
        sa.Column("confidence", sa.Numeric(5, 4)),
        sa.Column("llm_cost_usd", sa.Numeric(10, 6), server_default="0.0"),
        sa.Column("elapsed_ms", sa.Integer),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    # ── memory_entries (Second Brain) — with pgvector ─────────────────────
    op.create_table(
        "memory_entries",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="SET NULL")),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("error_type", sa.String(255), nullable=False),
        sa.Column("error_category", sa.String(64), nullable=False),
        sa.Column("error_message_template", sa.Text, nullable=False),
        sa.Column("fix_code", sa.Text, nullable=False),
        sa.Column("fix_description", sa.Text, nullable=False),
        sa.Column("fix_type", sa.String(64), nullable=False),
        sa.Column("source_layer", sa.String(32), nullable=False),
        sa.Column("success_count", sa.Integer, server_default="1"),
        sa.Column("failure_count", sa.Integer, server_default="0"),
        sa.Column("human_approved", sa.Boolean, server_default="false"),
        sa.Column("human_rejected", sa.Boolean, server_default="false"),
        sa.Column("confidence", sa.Numeric(5, 4), nullable=False, server_default="0.75"),
        sa.Column("source_dataset", sa.String(255)),
        sa.Column("source_session_id", UUID(as_uuid=True)),
        sa.Column("packages", JSONB, server_default="[]"),
        sa.Column("python_versions", JSONB, server_default="[]"),
        sa.Column("last_used_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    # Add embedding column via raw SQL (pgvector type)
    op.execute("ALTER TABLE memory_entries ADD COLUMN embedding vector(384)")

    op.create_unique_constraint("uq_memory_fingerprint_org", "memory_entries", ["fingerprint", "org_id"])
    op.create_index("ix_me_fingerprint", "memory_entries", ["fingerprint"])
    op.create_index("ix_me_error_type", "memory_entries", ["error_type"])
    op.create_index("ix_me_confidence", "memory_entries", ["confidence"])
    op.create_index("ix_me_packages_gin", "memory_entries", ["packages"], postgresql_using="gin")

    # HNSW index for fast ANN search (m=24, ef_construction=128)
    op.execute("""
        CREATE INDEX ix_me_embedding_hnsw
        ON memory_entries
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 24, ef_construction = 128)
    """)

    # ── repair_rules ──────────────────────────────────────────────────────
    op.create_table(
        "repair_rules",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("rule_id", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("error_types", JSONB, nullable=False),
        sa.Column("pattern_regex", sa.Text),
        sa.Column("conditions", JSONB, server_default="{}"),
        sa.Column("action_type", sa.String(64), nullable=False),
        sa.Column("action_template", sa.Text, nullable=False),
        sa.Column("confidence", sa.Numeric(5, 4), nullable=False),
        sa.Column("hit_count", sa.Integer, server_default="0"),
        sa.Column("success_count", sa.Integer, server_default="0"),
        sa.Column("last_hit_at", sa.DateTime(timezone=True)),
        sa.Column("is_active", sa.Boolean, server_default="true"),
        sa.Column("priority", sa.Integer, server_default="100"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    # ── audit_logs (append-only, tamper-evident) ──────────────────────────
    op.create_table(
        "audit_logs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), index=True),
        sa.Column("user_id", UUID(as_uuid=True), index=True),
        sa.Column("session_id", UUID(as_uuid=True), index=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("resource_type", sa.String(64)),
        sa.Column("resource_id", sa.String(255)),
        sa.Column("extra_data", JSONB, server_default="{}"),
        sa.Column("ip_address", sa.String(45)),
        sa.Column("user_agent", sa.String(512)),
        sa.Column("prev_hash", sa.String(64)),
        sa.Column("entry_hash", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), index=True),
    )
    op.create_index("ix_al_org_created", "audit_logs", ["org_id", "created_at"])
    op.create_index("ix_al_extra_data_gin", "audit_logs", ["extra_data"], postgresql_using="gin")

    # ── repair_events (event sourcing) ────────────────────────────────────
    op.create_table(
        "repair_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("repair_sessions.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("payload", JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    # ── outbox_messages ───────────────────────────────────────────────────
    op.create_table(
        "outbox_messages",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("aggregate_type", sa.String(64), nullable=False),
        sa.Column("aggregate_id", sa.String(255), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), index=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), index=True),
        sa.Column("retry_count", sa.Integer, server_default="0"),
        sa.Column("last_error", sa.Text),
    )

    # ── wiki_pages ────────────────────────────────────────────────────────
    op.create_table(
        "wiki_pages",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("slug", sa.String(255), nullable=False, unique=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("error_types", JSONB, server_default="[]"),
        sa.Column("packages", JSONB, server_default="[]"),
        sa.Column("tags", JSONB, server_default="[]"),
        sa.Column("view_count", sa.Integer, server_default="0"),
        sa.Column("source_session_id", UUID(as_uuid=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_wp_error_types_gin", "wiki_pages", ["error_types"], postgresql_using="gin")
    op.create_index("ix_wp_tags_gin", "wiki_pages", ["tags"], postgresql_using="gin")
    op.create_index("ix_wp_category", "wiki_pages", ["category"])


def downgrade() -> None:
    for table in reversed([
        "wiki_pages", "outbox_messages", "repair_events",
        "audit_logs", "repair_rules", "memory_entries",
        "repair_attempts", "repair_sessions",
        "refresh_tokens", "users", "organizations",
    ]):
        op.drop_table(table)
