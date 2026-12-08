"""Enforce event idempotency at the database boundary.

Revision ID: 0007_event_idempotency
Revises: 0006_recall_perf_idx
Create Date: 2026-10-25
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0007_event_idempotency"
down_revision = "0006_recall_perf_idx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    duplicate = connection.execute(
        sa.text(
            """
            SELECT namespace_id, agent_id, dedupe_key, COUNT(*) AS duplicate_count
            FROM memory_events
            WHERE dedupe_key IS NOT NULL
            GROUP BY namespace_id, agent_id, dedupe_key
            HAVING COUNT(*) > 1
            LIMIT 1
            """
        )
    ).mappings().first()
    if duplicate is not None:
        raise RuntimeError(
            "Cannot enforce memory event idempotency while duplicate keys exist: "
            f"namespace_id={duplicate['namespace_id']!r}, agent_id={duplicate['agent_id']!r}, "
            f"dedupe_key={duplicate['dedupe_key']!r}, count={duplicate['duplicate_count']}"
        )

    predicate_with_agent = sa.text("agent_id IS NOT NULL AND dedupe_key IS NOT NULL")
    op.create_index(
        "uq_memory_events_namespace_agent_dedupe",
        "memory_events",
        ["namespace_id", "agent_id", "dedupe_key"],
        unique=True,
        sqlite_where=predicate_with_agent,
        postgresql_where=predicate_with_agent,
    )

    predicate_without_agent = sa.text("agent_id IS NULL AND dedupe_key IS NOT NULL")
    op.create_index(
        "uq_memory_events_namespace_dedupe_without_agent",
        "memory_events",
        ["namespace_id", "dedupe_key"],
        unique=True,
        sqlite_where=predicate_without_agent,
        postgresql_where=predicate_without_agent,
    )


def downgrade() -> None:
    op.drop_index("uq_memory_events_namespace_dedupe_without_agent", table_name="memory_events")
    op.drop_index("uq_memory_events_namespace_agent_dedupe", table_name="memory_events")
