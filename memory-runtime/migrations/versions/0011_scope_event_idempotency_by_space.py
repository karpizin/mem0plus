"""Scope event idempotency by memory space.

Revision ID: 0011_event_space_dedupe
Revises: 0010_agent_external_ref
Create Date: 2026-10-26
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0011_event_space_dedupe"
down_revision = "0010_agent_external_ref"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_memory_events_namespace_dedupe_without_agent", table_name="memory_events")
    op.drop_index("uq_memory_events_namespace_agent_dedupe", table_name="memory_events")

    with_agent_and_space = sa.text(
        "agent_id IS NOT NULL AND space_id IS NOT NULL AND dedupe_key IS NOT NULL"
    )
    op.create_index(
        "uq_memory_events_namespace_agent_space_dedupe",
        "memory_events",
        ["namespace_id", "agent_id", "space_id", "dedupe_key"],
        unique=True,
        sqlite_where=with_agent_and_space,
        postgresql_where=with_agent_and_space,
    )

    with_agent_without_space = sa.text(
        "agent_id IS NOT NULL AND space_id IS NULL AND dedupe_key IS NOT NULL"
    )
    op.create_index(
        "uq_memory_events_namespace_agent_dedupe_without_space",
        "memory_events",
        ["namespace_id", "agent_id", "dedupe_key"],
        unique=True,
        sqlite_where=with_agent_without_space,
        postgresql_where=with_agent_without_space,
    )

    without_agent_with_space = sa.text(
        "agent_id IS NULL AND space_id IS NOT NULL AND dedupe_key IS NOT NULL"
    )
    op.create_index(
        "uq_memory_events_namespace_space_dedupe_without_agent",
        "memory_events",
        ["namespace_id", "space_id", "dedupe_key"],
        unique=True,
        sqlite_where=without_agent_with_space,
        postgresql_where=without_agent_with_space,
    )

    without_agent_or_space = sa.text(
        "agent_id IS NULL AND space_id IS NULL AND dedupe_key IS NOT NULL"
    )
    op.create_index(
        "uq_memory_events_namespace_dedupe_without_agent_space",
        "memory_events",
        ["namespace_id", "dedupe_key"],
        unique=True,
        sqlite_where=without_agent_or_space,
        postgresql_where=without_agent_or_space,
    )


def downgrade() -> None:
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
            "Cannot remove space-scoped event idempotency while cross-space keys exist: "
            f"namespace_id={duplicate['namespace_id']!r}, agent_id={duplicate['agent_id']!r}, "
            f"dedupe_key={duplicate['dedupe_key']!r}, count={duplicate['duplicate_count']}"
        )

    op.drop_index("uq_memory_events_namespace_dedupe_without_agent_space", table_name="memory_events")
    op.drop_index("uq_memory_events_namespace_space_dedupe_without_agent", table_name="memory_events")
    op.drop_index("uq_memory_events_namespace_agent_dedupe_without_space", table_name="memory_events")
    op.drop_index("uq_memory_events_namespace_agent_space_dedupe", table_name="memory_events")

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
