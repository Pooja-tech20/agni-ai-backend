from alembic import op
import sqlalchemy as sa

revision = "a8d3f6c1e902"
down_revision = "f7a2c9e4b6d1"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "users",
        "two_factor_secret",
        type_=sa.String(255),
        existing_type=sa.String(64),
        existing_nullable=True,
    )
    op.alter_column(
        "users",
        "two_factor_pending_secret",
        type_=sa.String(255),
        existing_type=sa.String(64),
        existing_nullable=True,
    )


def downgrade():
    op.alter_column(
        "users",
        "two_factor_pending_secret",
        type_=sa.String(64),
        existing_type=sa.String(255),
        existing_nullable=True,
    )
    op.alter_column(
        "users",
        "two_factor_secret",
        type_=sa.String(64),
        existing_type=sa.String(255),
        existing_nullable=True,
    )