"""Add simulated option contracts, master snapshots, and session selection."""
from alembic import op
import sqlalchemy as sa

revision = "0003_simulated_options"
down_revision = "0002_ll_lh_patterns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "option_contracts",
        sa.Column("instrument_identifier", sa.String(length=120), primary_key=True),
        sa.Column("underlying", sa.String(length=16), nullable=False),
        sa.Column("segment", sa.String(length=16), nullable=False),
        sa.Column("option_type", sa.String(length=4), nullable=False),
        sa.Column("strike_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("expiry", sa.Date(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("underlying = 'NIFTY'", name="ck_option_underlying_nifty"),
        sa.CheckConstraint("segment = 'OPTIONS'", name="ck_option_segment_options"),
        sa.CheckConstraint("option_type = 'CE'", name="ck_option_type_ce"),
        sa.CheckConstraint("strike_price > 0", name="ck_option_strike_positive"),
    )
    op.create_index("ix_option_contracts_expiry_strike", "option_contracts", ["expiry", "strike_price"])
    op.create_table(
        "option_master_snapshots",
        sa.Column("snapshot_id", sa.String(length=32), primary_key=True),
        sa.Column("reference_spot", sa.Numeric(14, 4), nullable=False),
        sa.Column("strike_step", sa.Numeric(8, 2), nullable=False),
        sa.Column("lot_size", sa.Integer(), nullable=False),
        sa.Column("expiry", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("reference_spot > 0", name="ck_option_snapshot_spot_positive"),
        sa.CheckConstraint("strike_step > 0", name="ck_option_snapshot_step_positive"),
        sa.CheckConstraint("lot_size > 0", name="ck_option_snapshot_lot_size_positive"),
    )
    op.create_index(
        "ix_option_master_snapshots_expiry_created", "option_master_snapshots", ["expiry", "created_at"]
    )
    op.create_table(
        "option_master_entries",
        sa.Column("snapshot_id", sa.String(length=32), primary_key=True),
        sa.Column("instrument_identifier", sa.String(length=120), primary_key=True),
        sa.Column("is_atm", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["snapshot_id"], ["option_master_snapshots.snapshot_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["instrument_identifier"], ["option_contracts.instrument_identifier"], ondelete="CASCADE"
        ),
    )
    op.create_table(
        "selected_instruments",
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("snapshot_id", sa.String(length=32), nullable=False),
        sa.Column("instrument_identifier", sa.String(length=120), nullable=False),
        sa.Column("algo_locked", sa.Boolean(), nullable=False),
        sa.Column("selected_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("unlocked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "instrument_identifier"],
            ["option_master_entries.snapshot_id", "option_master_entries.instrument_identifier"],
        ),
    )


def downgrade() -> None:
    op.drop_table("selected_instruments")
    op.drop_table("option_master_entries")
    op.drop_index("ix_option_master_snapshots_expiry_created", table_name="option_master_snapshots")
    op.drop_table("option_master_snapshots")
    op.drop_index("ix_option_contracts_expiry_strike", table_name="option_contracts")
    op.drop_table("option_contracts")
