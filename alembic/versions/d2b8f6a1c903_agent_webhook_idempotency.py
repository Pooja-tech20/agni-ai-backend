"""Add idempotency key to Agent webhook deliveries."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d2b8f6a1c903"
down_revision: Union[str, None] = "d1a7c9e4b2f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agent_webhook_deliveries", sa.Column("idempotency_key", sa.String(length=64), nullable=True))
    op.execute("UPDATE agent_webhook_deliveries SET idempotency_key = md5(id::text) WHERE idempotency_key IS NULL")
    op.alter_column("agent_webhook_deliveries", "idempotency_key", nullable=False)
    op.create_unique_constraint(
        "uq_agent_webhook_delivery_idempotency_key",
        "agent_webhook_deliveries",
        ["idempotency_key"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_agent_webhook_delivery_idempotency_key", "agent_webhook_deliveries", type_="unique")
    op.drop_column("agent_webhook_deliveries", "idempotency_key")
