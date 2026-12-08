"""Enforce external agent identity within a namespace.

Revision ID: 0010_agent_external_ref
Revises: 0009_memory_revision
Create Date: 2026-10-26
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0010_agent_external_ref"
down_revision = "0009_memory_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    duplicate = connection.execute(
        sa.text(
            """
            SELECT namespace_id, external_ref, COUNT(*) AS duplicate_count
            FROM agents
            WHERE external_ref IS NOT NULL
            GROUP BY namespace_id, external_ref
            HAVING COUNT(*) > 1
            LIMIT 1
            """
        )
    ).mappings().first()
    if duplicate is not None:
        raise RuntimeError(
            "Cannot enforce agent external identity while duplicate references exist: "
            f"namespace_id={duplicate['namespace_id']!r}, external_ref={duplicate['external_ref']!r}, "
            f"count={duplicate['duplicate_count']}"
        )

    predicate = sa.text("external_ref IS NOT NULL")
    op.create_index(
        "uq_agents_namespace_external_ref",
        "agents",
        ["namespace_id", "external_ref"],
        unique=True,
        sqlite_where=predicate,
        postgresql_where=predicate,
    )


def downgrade() -> None:
    op.drop_index("uq_agents_namespace_external_ref", table_name="agents")
