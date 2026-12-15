import sys
import asyncio

# On Windows, use WindowsSelectorEventLoopPolicy to prevent IOCP [WinError 64] "The specified network name is no longer available" crashes
if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except Exception:
        pass

import logging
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


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        from app.db import Base
        import app.broker.models  # register broker config models
        import app.daily_scanner.models  # register scanner models
        import app.strategy.algo_state  # register persisted algo run-state model
        import app.maintenance.db_cleanup  # register nightly cleanup run-state model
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
            import threading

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
            import threading

            def _resume_algos() -> None:
                try:
                    from app.strategy.algo_state import resume_all_running_algos
                    resumed = resume_all_running_algos()
                    if resumed:
                        logger.info("Resumed running algo for %d user(s) after restart", len(resumed))
                except Exception as resume_exc:
                    logger.warning("Could not resume running algos: %s", resume_exc)

            threading.Thread(target=_resume_algos, name="algo-resume", daemon=True).start()
        except Exception as exc:
            logger.warning("Could not schedule algo resume on startup: %s", exc)
    except Exception:
        logger.exception("Database is unavailable during startup")
    yield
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
for protected_router in (dashboard_router, market_data_router, strategy_router, options_router, risk_router, paper_router, portfolio_router, system_router, broker_router, legacy_motilal_router, daily_scanner_router, live_account_router):
    app.include_router(protected_router, dependencies=[Depends(require_authenticated_user)])


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error while processing %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
