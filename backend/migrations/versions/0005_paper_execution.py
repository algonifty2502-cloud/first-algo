"""Add paper orders, fills, positions, and trade records."""
from alembic import op
import sqlalchemy as sa

revision = "0005_paper_execution"
down_revision = "0004_risk_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_orders",
        sa.Column("order_id", sa.String(length=36), primary_key=True),
        sa.Column("client_order_id", sa.String(length=120), nullable=False),
        sa.Column("instrument_identifier", sa.String(length=120), nullable=False),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("requested_quantity", sa.Integer(), nullable=False),
        sa.Column("filled_quantity", sa.Integer(), nullable=False),
        sa.Column("average_fill_price", sa.Numeric(14, 4), nullable=True),
        sa.Column("reference_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("rejection_reason", sa.String(length=240), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("side IN ('BUY', 'SELL')", name="ck_paper_order_side"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PARTIALLY_FILLED', 'FILLED', 'CANCELLED', 'REJECTED')",
            name="ck_paper_order_status",
        ),
        sa.CheckConstraint("requested_quantity > 0", name="ck_paper_order_quantity_positive"),
        sa.CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= requested_quantity",
            name="ck_paper_order_filled_range",
        ),
        sa.UniqueConstraint("client_order_id", name="uq_paper_order_client_id"),
    )
    op.create_index(
        "ix_paper_orders_instrument_created",
        "paper_orders",
        ["instrument_identifier", "created_at"],
    )
    op.create_table(
        "paper_fills",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.String(length=36), sa.ForeignKey("paper_orders.order_id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_fill_id", sa.String(length=120), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("price", sa.Numeric(14, 4), nullable=False),
        sa.Column("filled_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_paper_fill_quantity_positive"),
        sa.CheckConstraint("price > 0", name="ck_paper_fill_price_positive"),
        sa.UniqueConstraint("client_fill_id", name="uq_paper_fill_client_id"),
    )
    op.create_index("ix_paper_fills_order_filled", "paper_fills", ["order_id", "filled_at"])
    op.create_table(
        "paper_positions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slot_id", sa.Integer(), nullable=False),
        sa.Column("instrument_identifier", sa.String(length=120), nullable=False),
        sa.Column("opening_order_id", sa.String(length=36), sa.ForeignKey("paper_orders.order_id"), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("average_entry_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("stop_loss_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("target_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("slot_id = 1", name="ck_paper_position_single_slot"),
        sa.CheckConstraint("quantity >= 0", name="ck_paper_position_quantity_nonnegative"),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_paper_position_status"),
    )
    op.create_index(
        "uq_one_open_paper_position",
        "paper_positions",
        ["slot_id"],
        unique=True,
        postgresql_where=sa.text("status = 'OPEN'"),
        sqlite_where=sa.text("status = 'OPEN'"),
    )
    op.create_table(
        "paper_trades",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("position_id", sa.Integer(), sa.ForeignKey("paper_positions.id"), nullable=False),
        sa.Column("instrument_identifier", sa.String(length=120), nullable=False),
        sa.Column("entry_quantity", sa.Integer(), nullable=False),
        sa.Column("exit_quantity", sa.Integer(), nullable=False),
        sa.Column("average_entry_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("average_exit_price", sa.Numeric(14, 4), nullable=True),
        sa.Column("gross_realized_pnl", sa.Numeric(16, 4), nullable=False),
        sa.Column("transaction_costs", sa.Numeric(16, 4), nullable=False),
        sa.Column("net_realized_pnl", sa.Numeric(16, 4), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("entry_quantity > 0 AND exit_quantity >= 0", name="ck_paper_trade_quantity_range"),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_paper_trade_status"),
        sa.UniqueConstraint("position_id", name="uq_paper_trade_position"),
    )
    op.create_index("ix_paper_trades_opened", "paper_trades", ["opened_at"])


def downgrade() -> None:
    op.drop_index("ix_paper_trades_opened", table_name="paper_trades")
    op.drop_table("paper_trades")
    op.drop_index("uq_one_open_paper_position", table_name="paper_positions")
    op.drop_table("paper_positions")
    op.drop_index("ix_paper_fills_order_filled", table_name="paper_fills")
    op.drop_table("paper_fills")
    op.drop_index("ix_paper_orders_instrument_created", table_name="paper_orders")
    op.drop_table("paper_orders")
