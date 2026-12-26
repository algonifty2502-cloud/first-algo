from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "NIFTY LL-LH Trading System"
    app_env: str = "development"
    app_secret_key: str
    database_url: str = "postgresql+psycopg://nifty_app:change-me@localhost:5432/nifty_trading"
    redis_url: str = "redis://localhost:6379/0"
    frontend_origins: str = "http://localhost:5173,http://127.0.0.1:5173,https://first-motilalniftyalgo-teal.vercel.app"
    auth_jwt_secret: str = ""
    auth_issuer: str = "nifty-trading-system"
    auth_audience: str = "nifty-dashboard"
    auth_access_minutes: int = 15
    auth_refresh_days: int = 7
    auth_cookie_secure: bool = False
    auth_cookie_samesite: str = "lax"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_ssl: bool = False
    frontend_url: str = "https://first-motilalniftyalgo-teal.vercel.app"
    angel_one_api_key: str = ""
    angel_one_client_code: str = ""
    angel_one_pin: str = ""
    angel_one_totp_key: str = ""
    # Optional: the public IP to report to Angel One (X-ClientPublicIP). Empty = detect it.
    angel_one_static_ip: str = ""
    # A new account is a request that the admin approves first. False: the account is created at once.
    signup_needs_approval: bool = True
    # One PIN for every user opens the Strategy page (at least 4 characters). Empty: locked for everyone.
    strategy_pin: str = ""
    # LIVE orders: MARKET = BUY, target and stop loss all go out as market orders the moment their level
    # is crossed. LIMIT = the earlier way (BUY waits at C2 high, target waits at its level).
    live_order_type: str = "MARKET"
    # Live option prices: SNAPQUOTE = last price with the best 5 buyers and sellers. LTP = last price only.
    option_feed_mode: str = "SNAPQUOTE"
    # NSE quantity freeze for one NIFTY options order (1755 = 27 lots since December 2026).
    nifty_freeze_quantity: int = 1755

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[3] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("database_url", mode="before")
    @classmethod
    def use_psycopg_driver(cls, value: object) -> object:
        if isinstance(value, str) and value.startswith("postgres://"):
            return "postgresql+psycopg://" + value.removeprefix("postgres://")
        if isinstance(value, str) and value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value.removeprefix("postgresql://")
        return value

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.frontend_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
