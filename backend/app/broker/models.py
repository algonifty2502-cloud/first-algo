from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class BrokerAccountConfigRecord(TenantScopedMixin, Base):
    """
    User-specific broker account configuration and connection state.
    Strictly isolated per application user via TenantScopedMixin.
    """
    __tablename__ = "broker_account_configs"
    __table_args__ = (
        UniqueConstraint("user_id", "broker", name="uq_user_broker_config"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker: Mapped[str] = mapped_column(String(32), nullable=False)  # ANGEL_ONE, ZERODHA, MOTILAL_OSWAL
    client_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    api_key_masked: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    connected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    token_expiry: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active_route: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), default="PAPER", nullable=False)
    live_trading_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    available_funds: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    used_margin: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2), nullable=True)
    encrypted_session_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class UserProxySettingRecord(TenantScopedMixin, Base):
    """The user's own static-IP proxy (VPS) for broker API calls, saved apart from any broker
    session: disconnecting / reconnecting a broker keeps it. Stored encrypted."""
    __tablename__ = "user_proxy_settings"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_proxy_settings_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    encrypted_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
