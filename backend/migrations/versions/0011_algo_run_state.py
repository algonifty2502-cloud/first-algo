"""Add algo_run_state table: persisted per-user Start/Pause switch for the algo."""
from alembic import op
import sqlalchemy as sa

revision = "0011_algo_run_state"
down_revision = "0010_broker_account_configs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "algo_run_state" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "algo_run_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("running", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ce_strike", sa.Numeric(10, 2), nullable=True),
        sa.Column("pe_strike", sa.Numeric(10, 2), nullable=True),
        sa.Column("expiry", sa.String(20), nullable=True),
        sa.Column("ce_lots", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("pe_lots", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("stopped_reason", sa.String(60), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", name="uq_algo_run_state_user"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "algo_run_state" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("algo_run_state")
