"""Add live_order_books: each day's Angel One order book, for LIVE order / trade / P&L history."""
from alembic import op
import sqlalchemy as sa

revision = "0018_live_order_books"
down_revision = "0017_live_trading_lease"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "live_order_books" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "live_order_books",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("day", sa.String(10), nullable=False, index=True),
        sa.Column("rows_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "day", name="uq_live_order_book_day"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "live_order_books" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("live_order_books")
