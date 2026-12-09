import json
import socket
import threading
import time
import urllib.parse
import urllib.request
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker, with_loader_criteria
from fastapi import Request
from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


class TenantScopedMixin:
    """Rows owned by an application user; legacy unowned rows are never exposed to users."""

    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True
    )


engine = create_engine(
    get_settings().database_url,
    pool_size=15,
    max_overflow=15,
    pool_timeout=15,
    pool_recycle=1800,
    pool_pre_ping=False,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

_DOH_CACHE_LOCK = threading.Lock()
_DOH_CACHE: dict[str, tuple[float, str]] = {}


def _resolve_host_ipv4_fallback(host: str, port: int) -> str | None:
    """Resolve host via DNS-over-HTTPS only when the OS DNS resolver fails."""
    try:
        socket.getaddrinfo(host, port)
        return None
    except socket.gaierror:
        pass

    now_mono = time.monotonic()
    with _DOH_CACHE_LOCK:
        cached = _DOH_CACHE.get(host)
        if cached and (now_mono - cached[0]) < 60.0:
            return cached[1]

    url = f"https://dns.google/resolve?name={urllib.parse.quote(host)}&type=A"
    req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for ans in payload.get("Answer", []):
            if ans.get("type") == 1 and ans.get("data"):
                ip = str(ans["data"])
                with _DOH_CACHE_LOCK:
                    _DOH_CACHE[host] = (now_mono, ip)
                return ip
    except Exception:
        return None
    return None


@event.listens_for(engine, "do_connect")
def _apply_hostaddr_on_dns_failure(_dialect, _conn_rec, _cargs, cparams) -> None:
    if engine.dialect.name == "sqlite":
        return
    host = cparams.get("host")
    if not host or "hostaddr" in cparams:
        return
    port = int(cparams.get("port") or 5432)
    ip = _resolve_host_ipv4_fallback(str(host), port)
    if ip:
        cparams["hostaddr"] = ip


@event.listens_for(engine, "checkout")
def _ping_stale_connection(dbapi_connection, connection_record, _connection_proxy) -> None:
    if engine.dialect.name == "sqlite":
        return
    last_used = connection_record.info.get("last_used")
    if last_used is not None and (time.monotonic() - last_used) < 45.0:
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SELECT 1")
    except Exception as exc:
        # A dropped idle connection: tell the pool to replace it instead of failing the request.
        from sqlalchemy.exc import DisconnectionError

        raise DisconnectionError(str(exc)) from exc
    finally:
        try:
            cursor.close()
        except Exception:
            pass
    connection_record.info["last_used"] = time.monotonic()


@event.listens_for(engine, "checkin")
def _mark_connection_used(_dbapi_connection, connection_record) -> None:
    connection_record.info["last_used"] = time.monotonic()


@event.listens_for(Session, "do_orm_execute")
def scope_queries_to_authenticated_user(execute_state) -> None:
    user_id = execute_state.session.info.get("user_id")
    if user_id and execute_state.is_select:
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                TenantScopedMixin,
                lambda model: model.user_id == user_id,
                include_aliases=True,
            )
        )


@event.listens_for(Session, "before_flush")
def assign_owner_to_new_rows(session: Session, _flush_context, _instances) -> None:
    user_id = session.info.get("user_id")
    if not user_id:
        return
    for row in session.new:
        if isinstance(row, TenantScopedMixin):
            if row.user_id is None:
                row.user_id = user_id
            elif row.user_id != user_id:
                raise PermissionError("cannot create a row for another application user")


def get_db(request: Request = None):
    session = SessionLocal()
    if request is not None:
        user_id = getattr(getattr(request, "state", None), "user_id", None)
        if user_id:
            session.info["user_id"] = user_id
    try:
        yield session
    finally:
        session.close()


# Ensure all TenantScoped models know about app_users
import app.auth.models  # noqa: E402, F401
