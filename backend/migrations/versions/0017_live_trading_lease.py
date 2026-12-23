"""Add live_trading_lease: which backend may send LIVE orders right now."""
from alembic import op
import sqlalchemy as sa

revision = "0017_live_trading_lease"
down_revision = "0016_user_proxy_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "live_trading_lease" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "live_trading_lease",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("owner_name", sa.String(120), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "live_trading_lease" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("live_trading_lease")
