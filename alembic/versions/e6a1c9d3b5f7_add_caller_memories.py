"""Add opt-in cross-call caller memory."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "e6a1c9d3b5f7"
down_revision: Union[str, None] = "d2b8f6a1c903"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "caller_memories",
        sa.Column("client_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("caller_number", sa.String(length=50), nullable=False),
        sa.Column("memory_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("last_call_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["last_call_id"], ["calls.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("client_id", "agent_id", "caller_number", name="uq_caller_memory_scope"),
    )
    op.create_index("ix_caller_memories_agent_updated", "caller_memories", ["agent_id", "updated_at"])


def downgrade() -> None:
    op.drop_index("ix_caller_memories_agent_updated", table_name="caller_memories")
    op.drop_table("caller_memories")
