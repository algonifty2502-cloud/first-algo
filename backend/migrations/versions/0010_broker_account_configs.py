"""Add broker_account_configs table for multi-user broker isolation."""
from alembic import op
import sqlalchemy as sa

revision = "0010_broker_account_configs"
down_revision = "0009_daily_pattern_scanner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "broker_account_configs" not in existing_tables:
        op.create_table(
            "broker_account_configs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("broker", sa.String(32), nullable=False),
            sa.Column("client_code", sa.String(64), nullable=True),
            sa.Column("api_key_masked", sa.String(64), nullable=True),
            sa.Column("connected", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("token_expiry", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_active_route", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("execution_mode", sa.String(16), nullable=False, server_default="PAPER"),
            sa.Column("live_trading_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("available_funds", sa.Numeric(14, 2), nullable=True),
            sa.Column("used_margin", sa.Numeric(14, 2), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", "broker", name="uq_user_broker_config"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "broker_account_configs" in existing_tables:
        op.drop_table("broker_account_configs")
