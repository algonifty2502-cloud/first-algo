"""Add db_maintenance_runs table: when each nightly cleanup group last completed."""
from alembic import op
import sqlalchemy as sa

revision = "0013_db_maintenance_runs"
down_revision = "0012_paper_daily_pnl_reset"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "db_maintenance_runs" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "db_maintenance_runs",
        sa.Column("job", sa.String(32), primary_key=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "db_maintenance_runs" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("db_maintenance_runs")
