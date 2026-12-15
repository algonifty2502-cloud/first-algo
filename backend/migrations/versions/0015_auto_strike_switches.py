"""Add per-side auto-strike switches to algo_run_state (both OFF by default)."""
from alembic import op
import sqlalchemy as sa

revision = "0015_auto_strike_switches"
down_revision = "0014_algo_side_switches"
branch_labels = None
depends_on = None


def _columns(bind) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns("algo_run_state")}


def upgrade() -> None:
    bind = op.get_bind()
    if "algo_run_state" not in set(sa.inspect(bind).get_table_names()):
        return
    existing = _columns(bind)
    for name in ("ce_auto_strike", "pe_auto_strike"):
        if name not in existing:
            op.add_column(
                "algo_run_state",
                sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()),
            )


def downgrade() -> None:
    bind = op.get_bind()
    if "algo_run_state" not in set(sa.inspect(bind).get_table_names()):
        return
    existing = _columns(bind)
    for name in ("pe_auto_strike", "ce_auto_strike"):
        if name in existing:
            op.drop_column("algo_run_state", name)
