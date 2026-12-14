"""Add per-side CE / PE on-off switches to algo_run_state (both ON by default)."""
from alembic import op
import sqlalchemy as sa

revision = "0014_algo_side_switches"
down_revision = "0013_db_maintenance_runs"
branch_labels = None
depends_on = None


def _columns(bind) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns("algo_run_state")}


def upgrade() -> None:
    bind = op.get_bind()
    if "algo_run_state" not in set(sa.inspect(bind).get_table_names()):
        return
    existing = _columns(bind)
    for name in ("ce_enabled", "pe_enabled"):
        if name not in existing:
            op.add_column(
                "algo_run_state",
                sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.true()),
            )


def downgrade() -> None:
    bind = op.get_bind()
    if "algo_run_state" not in set(sa.inspect(bind).get_table_names()):
        return
    existing = _columns(bind)
    for name in ("pe_enabled", "ce_enabled"):
        if name in existing:
            op.drop_column("algo_run_state", name)
