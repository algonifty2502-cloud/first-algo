from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.config import get_settings
from app.db import Base
from app.market_data import models  # noqa: F401 - register model metadata
from app.strategy import models as strategy_models  # noqa: F401 - register model metadata
from app.options import models as option_models  # noqa: F401 - register model metadata
from app.risk import models as risk_models  # noqa: F401 - register model metadata
from app.execution import models as execution_models  # noqa: F401 - register model metadata
from app.portfolio import models as portfolio_models  # noqa: F401 - register model metadata
from app.audit import models as audit_models  # noqa: F401 - register model metadata
from app.auth import models as auth_models  # noqa: F401 - register model metadata

# SQLite unit fixtures use nullable ownership metadata for internal test rows.
# PostgreSQL production migrations enforce owner IDs as NOT NULL, so mirror that
# stronger contract in Alembic's comparison metadata only.
for tenant_table in (
    "market_candles", "detected_patterns", "trading_signals", "risk_settings",
    "portfolio_account", "option_master_snapshots", "option_master_entries",
    "selected_instruments", "paper_orders", "paper_fills", "paper_positions",
    "paper_trades", "audit_events",
):
    Base.metadata.tables[tenant_table].c.user_id.nullable = False

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
