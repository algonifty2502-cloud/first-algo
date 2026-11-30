"""Add daily pattern scanner tables."""
from alembic import op
import sqlalchemy as sa

revision = "0009_daily_pattern_scanner"
down_revision = "0008_auth_tenants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. daily_scanner_instruments
    if "daily_scanner_instruments" not in existing_tables:
        op.create_table(
            "daily_scanner_instruments",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("symbol", sa.String(50), nullable=False),
            sa.Column("trading_symbol", sa.String(60), nullable=False),
            sa.Column("company_name", sa.String(200), nullable=False, server_default=""),
            sa.Column("instrument_token", sa.String(30), nullable=False),
            sa.Column("exchange", sa.String(10), nullable=False, server_default="NSE"),
            sa.Column("segment_category", sa.String(20), nullable=False),
            sa.Column("lot_size", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("tick_size", sa.Numeric(10, 4), nullable=False, server_default="0.05"),
            sa.Column("is_fno_eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", "symbol", name="uq_daily_scanner_symbol"),
        )
        op.create_index("ix_daily_scanner_inst_segment", "daily_scanner_instruments", ["segment_category"])
        op.create_index("ix_daily_scanner_inst_active", "daily_scanner_instruments", ["is_active"])

    # 2. daily_scanner_candles
    if "daily_scanner_candles" not in existing_tables:
        op.create_table(
            "daily_scanner_candles",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("symbol", sa.String(50), nullable=False),
            sa.Column("instrument_token", sa.String(30), nullable=False),
            sa.Column("candle_date", sa.Date(), nullable=False),
            sa.Column("open", sa.Numeric(14, 4), nullable=False),
            sa.Column("high", sa.Numeric(14, 4), nullable=False),
            sa.Column("low", sa.Numeric(14, 4), nullable=False),
            sa.Column("close", sa.Numeric(14, 4), nullable=False),
            sa.Column("volume", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("is_completed", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", "symbol", "candle_date", name="uq_daily_candle_symbol_date"),
        )
        op.create_index("ix_daily_candles_sym_date", "daily_scanner_candles", ["symbol", "candle_date"])

    # 3. daily_scanner_setups
    if "daily_scanner_setups" not in existing_tables:
        op.create_table(
            "daily_scanner_setups",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("fingerprint", sa.String(100), nullable=False),
            sa.Column("symbol", sa.String(50), nullable=False),
            sa.Column("instrument_token", sa.String(30), nullable=False),
            sa.Column("strategy_version", sa.String(40), nullable=False, server_default="DAILY_THREE_CANDLE_BREAKOUT_V1"),
            sa.Column("state", sa.String(50), nullable=False, server_default="IDLE"),
            sa.Column("status_message", sa.String(300), nullable=False, server_default="Setup initialized"),
            sa.Column("d1_date", sa.Date(), nullable=True),
            sa.Column("d1_open", sa.Numeric(14, 4), nullable=True),
            sa.Column("d1_high", sa.Numeric(14, 4), nullable=True),
            sa.Column("d1_low", sa.Numeric(14, 4), nullable=True),
            sa.Column("d1_close", sa.Numeric(14, 4), nullable=True),
            sa.Column("d1_volume", sa.Integer(), nullable=True),
            sa.Column("d2_date", sa.Date(), nullable=True),
            sa.Column("d2_open", sa.Numeric(14, 4), nullable=True),
            sa.Column("d2_high", sa.Numeric(14, 4), nullable=True),
            sa.Column("d2_low", sa.Numeric(14, 4), nullable=True),
            sa.Column("d2_close", sa.Numeric(14, 4), nullable=True),
            sa.Column("d2_volume", sa.Integer(), nullable=True),
            sa.Column("d2_low_broken", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("d2_high_breached", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("entry_trigger_level", sa.Numeric(14, 4), nullable=True),
            sa.Column("stop_loss_level", sa.Numeric(14, 4), nullable=True),
            sa.Column("d3_date", sa.Date(), nullable=True),
            sa.Column("d3_breakout_triggered", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("data_source", sa.String(30), nullable=False, server_default="ANGEL_ONE_SMARTAPI"),
            sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", "fingerprint", name="uq_daily_scanner_setup_fp"),
        )
        op.create_index("ix_daily_scanner_setup_sym_st", "daily_scanner_setups", ["symbol", "state"])

    # 4. daily_scanner_signals
    if "daily_scanner_signals" not in existing_tables:
        op.create_table(
            "daily_scanner_signals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("signal_id", sa.String(64), nullable=False),
            sa.Column("symbol", sa.String(50), nullable=False),
            sa.Column("trading_symbol", sa.String(60), nullable=False),
            sa.Column("company_name", sa.String(200), nullable=False, server_default=""),
            sa.Column("instrument_token", sa.String(30), nullable=False),
            sa.Column("segment_category", sa.String(20), nullable=False),
            sa.Column("strategy_version", sa.String(40), nullable=False, server_default="DAILY_THREE_CANDLE_BREAKOUT_V1"),
            sa.Column("signal_timestamp", sa.DateTime(timezone=True), nullable=False),
            sa.Column("d1_date", sa.Date(), nullable=False),
            sa.Column("d2_date", sa.Date(), nullable=False),
            sa.Column("d3_date", sa.Date(), nullable=False),
            sa.Column("d1_high", sa.Numeric(14, 4), nullable=False),
            sa.Column("d1_low", sa.Numeric(14, 4), nullable=False),
            sa.Column("d2_high", sa.Numeric(14, 4), nullable=False),
            sa.Column("d2_low", sa.Numeric(14, 4), nullable=False),
            sa.Column("entry_trigger_price", sa.Numeric(14, 4), nullable=False),
            sa.Column("stop_loss_reference", sa.Numeric(14, 4), nullable=False),
            sa.Column("current_price", sa.Numeric(14, 4), nullable=True),
            sa.Column("distance_from_trigger_pct", sa.Numeric(8, 4), nullable=True),
            sa.Column("status", sa.String(40), nullable=False, server_default="BUY_SIGNAL_GENERATED"),
            sa.Column("status_reason", sa.String(255), nullable=False, server_default=""),
            sa.Column("data_source", sa.String(30), nullable=False, server_default="ANGEL_ONE_SMARTAPI"),
            sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", "signal_id", name="uq_daily_scanner_signal_id"),
        )
        op.create_index("ix_daily_scanner_sig_status", "daily_scanner_signals", ["status"])
        op.create_index("ix_daily_scanner_sig_sym", "daily_scanner_signals", ["symbol"])

    # 5. daily_scanner_scan_jobs
    if "daily_scanner_scan_jobs" not in existing_tables:
        op.create_table(
            "daily_scanner_scan_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("job_id", sa.String(64), nullable=False, unique=True),
            sa.Column("scan_date", sa.Date(), nullable=False),
            sa.Column("total_eligible_stocks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_equity_stocks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_fno_stocks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("scanned_stocks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("pending_stocks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_stocks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("setups_found", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("signals_generated", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(30), nullable=False, server_default="PENDING"),
            sa.Column("error_summary", sa.Text(), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_daily_scan_job_status", "daily_scanner_scan_jobs", ["status"])

    # 6. daily_scanner_audit_logs
    if "daily_scanner_audit_logs" not in existing_tables:
        op.create_table(
            "daily_scanner_audit_logs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
            sa.Column("action", sa.String(60), nullable=False),
            sa.Column("symbol", sa.String(50), nullable=True),
            sa.Column("details", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_daily_scanner_audit_action", "daily_scanner_audit_logs", ["action"])
        op.create_index("ix_daily_scanner_audit_sym", "daily_scanner_audit_logs", ["symbol"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    for t in [
        "daily_scanner_audit_logs",
        "daily_scanner_scan_jobs",
        "daily_scanner_signals",
        "daily_scanner_setups",
        "daily_scanner_candles",
        "daily_scanner_instruments",
    ]:
        if t in existing_tables:
            op.drop_table(t)
