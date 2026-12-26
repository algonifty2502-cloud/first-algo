import sys
import asyncio

# On Windows, use WindowsSelectorEventLoopPolicy to prevent IOCP [WinError 64] "The specified network name is no longer available" crashes
if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except Exception:
        pass

import logging
import threading
import time
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi import Depends
from sqlalchemy import text

from app.api.routes import dashboard_router, router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db import engine
from app.market_data.provider import simulated_provider
from app.market_data.routes import router as market_data_router, ws_router as market_data_ws_router
from app.admin.routes import router as admin_router
from app.strategy.access import router as strategy_access_router
from app.strategy.routes import router as strategy_router
from app.options.routes import router as options_router
from app.risk.routes import router as risk_router
from app.execution.routes import router as paper_router
from app.portfolio.routes import router as portfolio_router
from app.audit.routes import router as system_router
from app.broker.routes import router as broker_router, legacy_motilal_router
from app.auth.routes import router as auth_router, require_authenticated_user
from app.daily_scanner.routes import router as daily_scanner_router
from app.live_account.routes import router as live_account_router

configure_logging()
logger = logging.getLogger(__name__)
settings = get_settings()


def _start_services() -> None:
    """Check the database, then start everything that trades or protects positions. Raises when the
    database is not reachable; nothing is started then."""
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    from app.db import Base
    import app.broker.models  # register broker config models
    import app.daily_scanner.models  # register scanner models
    import app.strategy.algo_state  # register persisted algo run-state model
    import app.maintenance.db_cleanup  # register nightly cleanup run-state model
    import app.live_account.history  # register the LIVE order history
    import app.execution.live_lease  # register the one-server LIVE trading lease
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE paper_positions DROP CONSTRAINT IF EXISTS ck_paper_position_single_slot"))
            has_new_ck = conn.execute(
                text("SELECT 1 FROM pg_constraint WHERE conname = 'ck_paper_position_slot_valid'")
            ).scalar()
            if not has_new_ck:
                conn.execute(text("ALTER TABLE paper_positions ADD CONSTRAINT ck_paper_position_slot_valid CHECK (slot_id IN (1, 2))"))
            conn.execute(text("ALTER TABLE broker_account_configs ADD COLUMN IF NOT EXISTS encrypted_session_json TEXT"))
            # CE / PE on-off switches (migration 0014); also covers a start without `alembic upgrade`.
            conn.execute(text("ALTER TABLE algo_run_state ADD COLUMN IF NOT EXISTS ce_enabled BOOLEAN NOT NULL DEFAULT TRUE"))
            conn.execute(text("ALTER TABLE algo_run_state ADD COLUMN IF NOT EXISTS pe_enabled BOOLEAN NOT NULL DEFAULT TRUE"))
            # Auto-strike switches (migration 0015).
            conn.execute(text("ALTER TABLE algo_run_state ADD COLUMN IF NOT EXISTS ce_auto_strike BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text("ALTER TABLE algo_run_state ADD COLUMN IF NOT EXISTS pe_auto_strike BOOLEAN NOT NULL DEFAULT FALSE"))
    logger.info("Database connectivity and schema verified")
    # Pre-warm additional pooled DB connections in background so initial requests avoid cold TLS handshakes
    if engine.dialect.name != "sqlite":
        def _warm_pool() -> None:
            conns = []
            try:
                for _ in range(3):
                    conns.append(engine.connect())
            except Exception:
                pass
            finally:
                for c in conns:
                    try:
                        c.close()
                    except Exception:
                        pass

        threading.Thread(target=_warm_pool, daemon=True).start()
    try:
        from app.risk.square_off import square_off_watchdog
        square_off_watchdog.start()
    except Exception as exc:
        logger.warning("Could not start intraday square-off watchdog: %s", exc)
    try:
        from app.execution.live_lease import live_lease
        from app.strategy.algo_state import reload_live_users
        live_lease.on_takeover = reload_live_users
        live_lease.start()
        from app.execution.live_monitor import live_monitor
        live_monitor.start()
    except Exception as exc:
        logger.warning("Could not start the LIVE trading lease: %s", exc)
    try:
        from app.options.instrument_refresh import instrument_refresher
        if engine.dialect.name != "sqlite":
            instrument_refresher.start()
    except Exception as exc:
        logger.warning("Could not start the contract list refresh: %s", exc)
    try:
        from app.maintenance.db_cleanup import db_cleanup_scheduler
        db_cleanup_scheduler.start()
    except Exception as exc:
        logger.warning("Could not start nightly DB cleanup scheduler: %s", exc)
    try:
        from app.market_data.routes import start_angel_one_feed_from_broker
        start_angel_one_feed_from_broker()
    except Exception as exc:
        logger.warning("Could not auto-start Angel One feed on startup: %s", exc)
    try:
        # Algos that were running before the restart keep running (paused ones stay paused).
        def _resume_algos() -> None:
            from app.execution.live_lease import live_lease
            from app.strategy.algo_state import protect_paused_positions, resume_all_running_algos, unresumed_users

            for _attempt in range(60):  # a database hiccup here must not leave positions unwatched
                try:
                    if live_lease.enforced and live_lease.in_window():
                        live_lease.renew()  # know who trades LIVE before the engines are loaded
                    resumed = resume_all_running_algos()
                    if resumed:
                        logger.info("Resumed running algo for %d user(s) after restart", len(resumed))
                    protect_paused_positions()
                    if not unresumed_users():
                        return
                except Exception as resume_exc:
                    logger.warning("Could not resume running algos: %s; trying again", resume_exc)
                time.sleep(STARTUP_RETRY_SECONDS)

        threading.Thread(target=_resume_algos, name="algo-resume", daemon=True).start()
    except Exception as exc:
        logger.warning("Could not schedule algo resume on startup: %s", exc)


STARTUP_RETRY_SECONDS = 5.0


def _retry_startup(stop: threading.Event) -> None:
    """The database was not reachable at start: keep trying, so positions never stay unwatched."""
    while not stop.wait(STARTUP_RETRY_SECONDS):
        try:
            _start_services()
            logger.warning("Database reachable again: trading services started")
            return
        except Exception as exc:
            logger.error("Database still unavailable (%s); trying again in %.0fs", exc, STARTUP_RETRY_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop_retry = threading.Event()
    try:
        _start_services()
    except Exception:
        logger.exception("Database is unavailable during startup; trying again in the background")
        threading.Thread(target=_retry_startup, args=(stop_retry,), name="startup-retry", daemon=True).start()
    yield
    stop_retry.set()
    try:
        from app.execution.live_monitor import live_monitor
        live_monitor.stop()
    except Exception:
        pass
    try:
        from app.execution.live_lease import live_lease
        live_lease.stop()  # hands LIVE trading to the next server at once
    except Exception:
        pass
    try:
        from app.options.instrument_refresh import instrument_refresher
        instrument_refresher.stop()
    except Exception:
        pass
    try:
        from app.risk.square_off import square_off_watchdog
        square_off_watchdog.stop()
    except Exception:
        pass
    try:
        from app.maintenance.db_cleanup import db_cleanup_scheduler
        db_cleanup_scheduler.stop()
    except Exception:
        pass
    try:
        from app.market_data.angel_one_feed import angel_one_feed
        angel_one_feed.stop()
    except Exception:
        pass
    await simulated_provider.stop_all()
    engine.dispose()


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    """For Railway's health check: the server answers. It does not depend on the database, so a
    database hiccup never makes Railway restart a server that is watching a stop loss."""
    return {"status": "ok"}
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
)


CSRF_EXEMPT_PATHS = {
    "/api/v1/auth/login",
    "/api/v1/auth/signup",
    "/api/v1/auth/forgot-password",
    "/api/v1/auth/reset-password",
    "/api/v1/auth/verify-email",
}


_SLOW_REQUEST_MS = 500.0


@app.middleware("http")
async def log_slow_requests(request: Request, call_next):
    """Every response carries its server time; anything over 0.5 s is logged for follow-up."""
    started = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - started) * 1000
    response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.0f}"
    if elapsed_ms > _SLOW_REQUEST_MS:
        logger.warning("SLOW %s %s took %.0f ms", request.method, request.url.path, elapsed_ms)
    return response


@app.middleware("http")
async def enforce_cookie_csrf(request: Request, call_next):
    if (
        request.method not in {"GET", "HEAD", "OPTIONS"}
        and request.url.path not in CSRF_EXEMPT_PATHS
        and (request.cookies.get("nifty_access") or request.cookies.get("nifty_refresh"))
    ):
        cookie_token = request.cookies.get("nifty_csrf", "")
        header_token = request.headers.get("x-csrf-token", "")
        if not cookie_token or not header_token or not secrets.compare_digest(cookie_token, header_token):
            return JSONResponse(status_code=403, content={"detail": "CSRF validation failed"})
    return await call_next(request)
app.include_router(router)
app.include_router(auth_router)
app.include_router(market_data_ws_router)
for protected_router in (dashboard_router, market_data_router, strategy_access_router, strategy_router, options_router, risk_router, paper_router, portfolio_router, system_router, broker_router, legacy_motilal_router, daily_scanner_router, live_account_router, admin_router):
    app.include_router(protected_router, dependencies=[Depends(require_authenticated_user)])


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error while processing %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
