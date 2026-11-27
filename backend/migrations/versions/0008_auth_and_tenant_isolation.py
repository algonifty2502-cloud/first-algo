"""Add application authentication and owner-scoped trading data."""
from alembic import op
import sqlalchemy as sa

revision = "0008_auth_tenants"
down_revision = "0007_system_audit_logs"
branch_labels = None
depends_on = None

LEGACY_USER = "00000000-0000-0000-0000-000000000001"
TENANT_TABLES = (
    "market_candles", "detected_patterns", "trading_signals", "risk_settings",
    "portfolio_account", "option_master_snapshots", "option_master_entries",
    "selected_instruments", "paper_orders", "paper_fills", "paper_positions",
    "paper_trades", "audit_events",
)


def upgrade() -> None:
    op.create_table(
        "app_users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.Column("client_id", sa.String(30), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("password_hash", sa.String(512), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_email_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("role", sa.String(16), nullable=False, server_default="user"),
        sa.Column("verification_token_hash", sa.String(64)),
        sa.Column("verification_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("client_id", name="uq_app_users_client_id"),
        sa.UniqueConstraint("email", name="uq_app_users_email"),
        sa.CheckConstraint("role IN ('user', 'admin')", name="ck_app_users_role"),
    )
    op.create_index("ix_app_users_active", "app_users", ["is_active"])
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("jti", sa.String(64), nullable=False),
        sa.Column("hashed_refresh_token", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("jti", name="uq_auth_sessions_jti"),
    )
    op.create_index("ix_auth_sessions_user_active", "auth_sessions", ["user_id", "revoked_at"])
    op.create_table(
        "password_reset_tokens",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("hashed_reset_token", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_password_reset_user_created", "password_reset_tokens", ["user_id", "created_at"])
    op.create_table(
        "auth_rate_limits",
        sa.Column("key_hash", sa.String(64), primary_key=True),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    # Preserve old rows under a deliberately disabled identity. None of this account's
    # data is visible to newly registered users.
    op.execute(sa.text("""INSERT INTO app_users (id, full_name, client_id, email, password_hash, is_active, is_email_verified, role)
                         VALUES (:id, 'Legacy system data', 'LEGACY_DISABLED', 'legacy-disabled@invalid.local', '!disabled!', false, false, 'user')""").bindparams(id=LEGACY_USER))

    for table in TENANT_TABLES:
        op.add_column(table, sa.Column("user_id", sa.String(36), nullable=True))
        op.execute(sa.text(f"UPDATE {table} SET user_id = :legacy WHERE user_id IS NULL").bindparams(legacy=LEGACY_USER))
        op.alter_column(table, "user_id", nullable=False)
        op.create_foreign_key(f"fk_{table}_user_id", table, "app_users", ["user_id"], ["id"], ondelete="CASCADE")
        op.create_index(f"ix_{table}_user_id", table, ["user_id"])

    op.drop_constraint("uq_market_candle_key", "market_candles", type_="unique")
    op.create_unique_constraint("uq_market_candle_key", "market_candles", ["user_id", "instrument_id", "timeframe_minutes", "timestamp"])
    op.drop_constraint("uq_trading_signal_event_id", "trading_signals", type_="unique")
    op.drop_constraint("trading_signals_event_id_fkey", "trading_signals", type_="foreignkey")
    op.drop_constraint("uq_detected_pattern_event_id", "detected_patterns", type_="unique")
    op.create_unique_constraint("uq_detected_pattern_event_id", "detected_patterns", ["user_id", "event_id"])
    op.create_unique_constraint("uq_trading_signal_event_id", "trading_signals", ["user_id", "event_id"])
    op.create_foreign_key("fk_signal_pattern_owner", "trading_signals", "detected_patterns", ["user_id", "event_id"], ["user_id", "event_id"], ondelete="CASCADE")

    op.create_unique_constraint("uq_option_snapshot_owner", "option_master_snapshots", ["user_id", "snapshot_id"])
    op.create_unique_constraint("uq_option_entry_owner", "option_master_entries", ["user_id", "snapshot_id", "instrument_identifier"])
    op.create_foreign_key("fk_option_entry_snapshot_owner", "option_master_entries", "option_master_snapshots", ["user_id", "snapshot_id"], ["user_id", "snapshot_id"], ondelete="CASCADE")
    op.drop_constraint("selected_instruments_snapshot_id_instrument_identifier_fkey", "selected_instruments", type_="foreignkey")
    op.execute("ALTER TABLE selected_instruments ADD COLUMN id SERIAL")
    op.drop_constraint("selected_instruments_pkey", "selected_instruments", type_="primary")
    op.create_primary_key("selected_instruments_pkey", "selected_instruments", ["id"])
    op.create_unique_constraint("uq_selected_instrument_user_session", "selected_instruments", ["user_id", "session_date"])
    op.create_foreign_key("fk_selected_entry_owner", "selected_instruments", "option_master_entries", ["user_id", "snapshot_id", "instrument_identifier"], ["user_id", "snapshot_id", "instrument_identifier"])

    op.drop_constraint("ck_risk_settings_singleton", "risk_settings", type_="check")
    op.create_unique_constraint("uq_risk_settings_user", "risk_settings", ["user_id"])
    op.drop_constraint("ck_portfolio_account_singleton", "portfolio_account", type_="check")
    op.create_unique_constraint("uq_portfolio_account_user", "portfolio_account", ["user_id"])

    op.drop_constraint("uq_paper_order_client_id", "paper_orders", type_="unique")
    op.create_unique_constraint("uq_paper_order_client_id", "paper_orders", ["user_id", "client_order_id"])
    op.drop_constraint("uq_paper_fill_client_id", "paper_fills", type_="unique")
    op.create_unique_constraint("uq_paper_fill_client_id", "paper_fills", ["user_id", "client_fill_id"])
    op.drop_index("uq_one_open_paper_position", table_name="paper_positions")
    op.create_index("uq_one_open_paper_position", "paper_positions", ["slot_id", "user_id"], unique=True, postgresql_where=sa.text("status = 'OPEN'"))


def downgrade() -> None:
    raise RuntimeError("Authentication/tenant migration is intentionally irreversible: downgrading would merge user data.")
