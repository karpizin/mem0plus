"""Add optimistic revisions to durable memory units.

Revision ID: 0009_memory_revision
Revises: 0008_job_leases
Create Date: 2026-10-26
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0009_memory_revision"
down_revision = "0008_job_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("memory_units") as batch_op:
        batch_op.add_column(
            sa.Column(
                "revision",
                sa.Integer(),
                server_default=sa.text("1"),
                nullable=False,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("memory_units") as batch_op:
        batch_op.drop_column("revision")
