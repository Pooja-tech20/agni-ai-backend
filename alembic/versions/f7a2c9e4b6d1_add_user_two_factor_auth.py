
"""Add two-factor authentication fields to users."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f7a2c9e4b6d1"
down_revision: Union[str, None] = "ce5a4cc56e3e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "two_factor_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "users",
        sa.Column("two_factor_secret", sa.String(64), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("two_factor_pending_secret", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "two_factor_pending_secret")
    op.drop_column("users", "two_factor_secret")
    op.drop_column("users", "two_factor_enabled")
