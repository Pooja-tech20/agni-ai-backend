"""Add persistent worker heartbeat metadata to calls.

Revision ID: c8d4e6f1a902
Revises: 094c5c664cc1
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c8d4e6f1a902"
down_revision: Union[str, None] = "094c5c664cc1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "calls",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "calls",
        sa.Column("worker_pid", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_calls_web_worker_recovery",
        "calls",
        ["heartbeat_at", "worker_pid"],
        unique=False,
        postgresql_where=sa.text(
            "status = 'in_progress' AND channel = 'web' AND heartbeat_at IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_calls_web_worker_recovery", table_name="calls")
    op.drop_column("calls", "worker_pid")
    op.drop_column("calls", "heartbeat_at")
