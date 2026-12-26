"""Test-suite isolation: never touch the real database or a real broker.

`app.core.config` reads the repo-root `.env`, whose DATABASE_URL is the production
Postgres. Any code path a test does not monkeypatch (background threads, the candle
aggregator, broker-registry restore, `resume_all_running_algos`, ...) would otherwise
fall back to `app.db.SessionLocal` and read or write production data.

This conftest runs before any test module imports `app`, and:
  1. points DATABASE_URL at a throwaway SQLite file (env vars win over `.env`),
     and blanks the Angel One credentials;
  2. refuses any non-SQLite DB connection from any SQLAlchemy engine;
  3. refuses outbound network to anything but loopback (Angel One REST and
     WebSocket, DNS-over-HTTPS, SMTP, ...);
  4. stops the Angel One feed (live or paper-simulation thread) after each test,
     so its ticks cannot leak into later tests.
"""
from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import tempfile

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="nifty_tests_")
_FALLBACK_DB = os.path.join(_TMP_DIR, "fallback.db").replace("\\", "/")

os.environ["DATABASE_URL"] = f"sqlite:///{_FALLBACK_DB}"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"
for _key in ("ANGEL_ONE_API_KEY", "ANGEL_ONE_CLIENT_CODE", "ANGEL_ONE_PIN", "ANGEL_ONE_TOTP_KEY"):
    os.environ[_key] = ""
for _key in ("SMTP_HOST", "SMTP_FROM", "SMTP_USERNAME", "SMTP_PASSWORD"):
    os.environ[_key] = ""  # tests never send real email
os.environ["SIGNUP_NEEDS_APPROVAL"] = "false"  # test_admin.py checks the approval
os.environ.setdefault("APP_SECRET_KEY", "test-app-secret-key")
os.environ.setdefault("AUTH_JWT_SECRET", "test-auth-jwt-secret-test-auth-jwt-secret")

# --- 3. network guard (installed before `app` is imported) -------------------------

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver", "0.0.0.0", ""}


class BlockedNetworkError(OSError):
    pass


def _is_local(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    host = str(host).strip("[]").lower()
    return host in _LOCAL_HOSTS or host.startswith("127.") or host.endswith(".localhost")


_real_getaddrinfo = socket.getaddrinfo
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _is_ip_literal(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    try:
        ipaddress.ip_address(str(host).strip("[]"))
        return True
    except ValueError:
        return False


def _guarded_getaddrinfo(host, *args, **kwargs):
    # An IP literal resolves without DNS; connecting to it is still checked below.
    if not _is_local(host) and not _is_ip_literal(host):
        raise BlockedNetworkError(f"tests may not resolve external host {host!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


def _addr_host(address):
    return address[0] if isinstance(address, tuple) and address else None


def _guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(_addr_host(address)):
        raise BlockedNetworkError(f"tests may not connect to {address!r}")
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(_addr_host(address)):
        raise BlockedNetworkError(f"tests may not connect to {address!r}")
    return _real_connect_ex(self, address)


socket.getaddrinfo = _guarded_getaddrinfo
socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex

# --- 1/2. database guard ----------------------------------------------------------

from sqlalchemy import event  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402


@event.listens_for(Engine, "do_connect")
def _only_sqlite(dialect, _conn_rec, _cargs, _cparams):
    if dialect.name != "sqlite":
        raise RuntimeError(f"tests may not open a {dialect.name} connection; use SQLite")


import app.db as app_db  # noqa: E402

if app_db.engine.dialect.name != "sqlite":  # pragma: no cover - safety net
    pytest.exit(f"refusing to run tests against {app_db.engine.url!r}", returncode=3)

import app.main  # noqa: E402,F401  (registers every model on Base.metadata)

app_db.Base.metadata.create_all(app_db.engine)


# --- 4. per-test cleanup ------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_broker_read_gap(monkeypatch):
    """The fake broker has no request limit; test_live_medium checks the spacing itself."""
    from app.broker.angel_one import AngelOneAdapter

    monkeypatch.setattr(AngelOneAdapter, "_READ_GAP_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _stop_angel_one_feed():
    yield
    from app.market_data.angel_one_feed import angel_one_feed

    if angel_one_feed._running or (angel_one_feed._thread and angel_one_feed._thread.is_alive()):
        angel_one_feed.stop()


def pytest_unconfigure(config):
    try:
        app_db.engine.dispose()
    except Exception:
        pass
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _strategy_unlocked(request, monkeypatch):
    """The Strategy page's PIN is entered, except for the tests of the PIN itself."""
    if "strategy_pin" not in request.node.nodeid:
        monkeypatch.setattr("app.strategy.access.is_open", lambda _request, _user_id: True)
