"""
Scanner Service orchestrating daily pattern detection across the NSE universe.
Strictly SIGNAL GENERATION ONLY.
Zero execution capabilities.

All candles come from the connected Angel One account (SmartAPI historical
getCandleData, ONE_DAY interval) and, for the still-forming session, the
SmartAPI market quote (OHLC). No synthetic / demo candles are ever created.
"""
import json
import logging
import threading
import time as time_mod
import urllib.error
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from sqlalchemy import func, desc

from app.daily_scanner.models import (
    DailyScannerInstrument,
    DailyScannerCandle,
    DailyScannerSetup,
    DailyScannerSignal,
    DailyScannerScanJob,
    DailyScannerAuditLog,
)
from app.daily_scanner.strategy_engine import (
    DailyCandle,
    DailyThreeCandleEngine,
    DailyStrategyState,
    STRATEGY_VERSION,
)

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
MARKET_OPEN_IST = time(9, 15)
# Daily close is settled shortly after 15:30 IST; before this the day's candle is "forming".
MARKET_CLOSE_SETTLED_IST = time(15, 40)
HISTORY_LOOKBACK_DAYS = 30
PROGRESS_COMMIT_EVERY = 20
LEGACY_PURGE_ACTION = "DAILY_SCANNER_RESET_V2"

_LEGACY_PURGED_USERS: set = set()
_RUNNING_LOCK = threading.Lock()
_RUNNING_SCANS: Dict[str, Tuple[str, threading.Thread]] = {}


class DailyScanUnavailable(RuntimeError):
    """Raised when real market data cannot be fetched (e.g. Angel One not connected)."""


class CandleFetchError(RuntimeError):
    """Raised when Angel One refuses a candle / quote request."""


def _ist_now() -> datetime:
    return datetime.now(IST)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _last_settled_close_utc(now_ist: datetime) -> datetime:
    """Most recent weekday session close (15:40 IST) that is not in the future."""
    day = now_ist.date()
    while True:
        if day.weekday() < 5:
            close_dt = datetime.combine(day, MARKET_CLOSE_SETTLED_IST, IST)
            if close_dt <= now_ist:
                return close_dt.astimezone(timezone.utc)
        day -= timedelta(days=1)


def _to_daily(c: DailyScannerCandle) -> DailyCandle:
    return DailyCandle(
        candle_date=c.candle_date,
        open=Decimal(str(c.open)),
        high=Decimal(str(c.high)),
        low=Decimal(str(c.low)),
        close=Decimal(str(c.close)),
        volume=c.volume or 0,
    )


def _job_dict(job: DailyScannerScanJob) -> Dict[str, Any]:
    return {
        "job_id": job.job_id,
        "status": job.status,
        "scan_date": job.scan_date.isoformat() if job.scan_date else None,
        "total_eligible_stocks": job.total_eligible_stocks,
        "scanned_stocks": job.scanned_stocks,
        "pending_stocks": job.pending_stocks,
        "failed_stocks": job.failed_stocks,
        "setups_found": job.setups_found,
        "signals_generated": job.signals_generated,
        "error_summary": job.error_summary,
    }


def _price(raw: Any) -> Decimal:
    return Decimal(str(raw)).quantize(Decimal("0.0001"))


class AngelOneDailyCandleFetcher:
    """
    Reads real daily candles / live OHLC from the user's connected Angel One
    account, respecting SmartAPI rate limits (getCandleData ~3 req/s).
    """

    HISTORY_PATH = "/rest/secure/angelbroking/historical/v1/getCandleData"
    QUOTE_PATH = "/rest/secure/angelbroking/market/v1/quote/"
    MIN_HISTORY_GAP_SECONDS = 0.4
    MIN_QUOTE_GAP_SECONDS = 1.0
    QUOTE_BATCH_SIZE = 50
    MAX_ATTEMPTS = 4

    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter
        self._last_call: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _pace(self, key: str, gap: float) -> None:
        with self._lock:
            wait = self._last_call.get(key, 0.0) + gap - time_mod.monotonic()
            if wait > 0:
                time_mod.sleep(wait)
            self._last_call[key] = time_mod.monotonic()

    def _request(self, key: str, gap: float, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        last_error = "unknown error"
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            self._pace(key, gap)
            try:
                res = self.adapter._smartapi_request(path, payload=payload, method="POST")
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code in (403, 429) and attempt < self.MAX_ATTEMPTS:
                    time_mod.sleep(1.5 * attempt)
                    continue
                raise CandleFetchError(f"Angel One request failed: {last_error}") from exc
            if not isinstance(res, dict):
                raise CandleFetchError("Angel One returned an unexpected response.")
            message = str(res.get("message") or "")
            if res.get("status") is False and "rate" in message.lower() and attempt < self.MAX_ATTEMPTS:
                last_error = message
                time_mod.sleep(1.5 * attempt)
                continue
            return res
        raise CandleFetchError(f"Angel One request failed: {last_error}")

    def fetch_daily_candles(self, token: str, from_dt: datetime, to_dt: datetime) -> List[DailyCandle]:
        payload = {
            "exchange": "NSE",
            "symboltoken": str(token),
            "interval": "ONE_DAY",
            "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
            "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
        }
        res = self._request("history", self.MIN_HISTORY_GAP_SECONDS, self.HISTORY_PATH, payload)
        if res.get("status") is False:
            raise CandleFetchError(str(res.get("message") or res.get("errorcode") or "getCandleData refused"))
        candles: Dict[date, DailyCandle] = {}
        for row in res.get("data") or []:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            day = date.fromisoformat(str(row[0])[:10])
            candles[day] = DailyCandle(
                candle_date=day,
                open=_price(row[1]),
                high=_price(row[2]),
                low=_price(row[3]),
                close=_price(row[4]),
                volume=int(float(row[5])) if len(row) > 5 and row[5] is not None else 0,
            )
        return [candles[d] for d in sorted(candles)]

    def fetch_today_ohlc(self, tokens: List[str], session_date: date) -> Dict[str, DailyCandle]:
        """Live OHLC (close = LTP) of the forming session, 50 tokens per request."""
        out: Dict[str, DailyCandle] = {}
        for i in range(0, len(tokens), self.QUOTE_BATCH_SIZE):
            batch = [str(t) for t in tokens[i:i + self.QUOTE_BATCH_SIZE]]
            res = self._request(
                "quote",
                self.MIN_QUOTE_GAP_SECONDS,
                self.QUOTE_PATH,
                {"mode": "OHLC", "exchangeTokens": {"NSE": batch}},
            )
            if res.get("status") is False:
                raise CandleFetchError(str(res.get("message") or "quote refused"))
            for q in (res.get("data") or {}).get("fetched") or []:
                try:
                    o, h, l, ltp = (_price(q[k]) for k in ("open", "high", "low", "ltp"))
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
                if o <= 0 or h <= 0 or l <= 0 or ltp <= 0:
                    continue  # no trade yet in this session
                out[str(q.get("symbolToken"))] = DailyCandle(
                    candle_date=session_date, open=o, high=h, low=l, close=ltp, volume=0
                )
        return out


def resolve_angel_candle_fetcher(db: Session) -> AngelOneDailyCandleFetcher:
    """Returns a fetcher bound to the user's connected Angel One account."""
    from app.broker.base import BrokerType
    from app.broker.registry import get_user_broker_registry

    user_id = db.info.get("user_id")
    try:
        adapter = get_user_broker_registry(user_id, db=db).get_adapter(BrokerType.ANGEL_ONE)
    except Exception as exc:
        raise DailyScanUnavailable(f"Angel One adapter unavailable: {exc}") from exc
    connected = bool(getattr(adapter, "_connected", False) and getattr(adapter, "_jwt_token", None))
    real_session = bool(getattr(adapter, "_live_authenticated", False) or not getattr(adapter, "_sandbox", True))
    if not (connected and real_session):
        raise DailyScanUnavailable(
            "Angel One account is not connected. Connect Angel One in Multi-Broker to fetch real daily candles."
        )
    return AngelOneDailyCandleFetcher(adapter)


class DailyScannerService:
    """
    Coordinates daily data retrieval, pattern scanning, and signal generation.
    """

    def __init__(self, user_id: str | None = None) -> None:
        self.user_id = user_id
        # In-memory registry of active stock engines keyed by (user_id, symbol)
        self._active_engines: Dict[Tuple[str, str], DailyThreeCandleEngine] = {}

    def _uid(self, db: Session) -> Optional[str]:
        return db.info.get("user_id") or self.user_id

    def get_or_create_engine(self, symbol: str, instrument_token: str, db: Optional[Session] = None) -> DailyThreeCandleEngine:
        uid = self._uid(db) if db is not None else self.user_id
        key = (uid or "", symbol)
        if key not in self._active_engines:
            self._active_engines[key] = DailyThreeCandleEngine(
                symbol=symbol,
                instrument_token=instrument_token,
                user_id=uid,
            )
        return self._active_engines[key]

    def record_daily_candle(
        self,
        db: Session,
        symbol: str,
        instrument_token: str,
        candle_date: date,
        open_: Decimal,
        high: Decimal,
        low: Decimal,
        close: Decimal,
        volume: int = 0,
    ) -> DailyScannerCandle:
        """Saves or updates a daily candle record."""
        existing = (
            db.query(DailyScannerCandle)
            .filter(
                DailyScannerCandle.symbol == symbol,
                DailyScannerCandle.candle_date == candle_date,
            )
            .first()
        )
        if existing:
            existing.open = open_
            existing.high = high
            existing.low = low
            existing.close = close
            existing.volume = volume
            return existing

        candle = DailyScannerCandle(
            user_id=self._uid(db),
            symbol=symbol,
            instrument_token=instrument_token,
            candle_date=candle_date,
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=volume,
            is_completed=True,
        )
        db.add(candle)
        return candle

    # ------------------------------------------------------------------
    # One-time removal of legacy demo data
    # ------------------------------------------------------------------
    def purge_legacy_demo_data(self, db: Session) -> bool:
        """
        Earlier builds generated synthetic candles / setups / signals and a
        seed stock list. Remove all of it once per user so that only real
        Angel One data is ever shown. Returns True if a purge ran.
        """
        uid = self._uid(db)
        if not uid or uid in _LEGACY_PURGED_USERS:
            return False
        marker = (
            db.query(DailyScannerAuditLog.id)
            .filter(
                DailyScannerAuditLog.user_id == uid,
                DailyScannerAuditLog.action == LEGACY_PURGE_ACTION,
            )
            .first()
        )
        if marker:
            _LEGACY_PURGED_USERS.add(uid)
            return False

        for model in (DailyScannerSignal, DailyScannerSetup, DailyScannerCandle, DailyScannerScanJob):
            db.query(model).filter(model.user_id == uid).delete(synchronize_session=False)
        # Instruments are re-created from the real instrument master on the next sync.
        db.query(DailyScannerInstrument).filter(DailyScannerInstrument.user_id == uid).update(
            {DailyScannerInstrument.is_active: False}, synchronize_session=False
        )
        db.add(DailyScannerAuditLog(
            user_id=uid,
            action=LEGACY_PURGE_ACTION,
            symbol=None,
            details=json.dumps({"note": "Removed legacy demo candles, setups, signals and seed universe."}),
        ))
        db.commit()
        _LEGACY_PURGED_USERS.add(uid)
        logger.info("Daily Scanner: removed legacy demo data for user %s", uid)
        return True

    def reconcile_stale_jobs(self, db: Session) -> None:
        """
        A job stays RUNNING only while its scan thread is alive in this process.
        Jobs orphaned by a restart are marked as interrupted so the UI is not stuck.
        """
        uid = self._uid(db)
        with _RUNNING_LOCK:
            running = _RUNNING_SCANS.get(uid or "")
            live_job_id = running[0] if running and running[1].is_alive() else None
        q = db.query(DailyScannerScanJob).filter(DailyScannerScanJob.status == "RUNNING")
        if uid:
            q = q.filter(DailyScannerScanJob.user_id == uid)
        changed = False
        for job in q.all():
            if job.job_id != live_job_id:
                job.status = "FAILED"
                job.error_summary = "Interrupted (server restarted before the scan finished)."
                job.completed_at = datetime.now(timezone.utc)
                changed = True
        if changed:
            db.commit()

    # ------------------------------------------------------------------
    # Background scan orchestration
    # ------------------------------------------------------------------
    def start_daily_scan(
        self,
        db: Session,
        target_date: Optional[date] = None,
        symbols_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Starts a real-data scan in the background and returns the job immediately.
        Raises DailyScanUnavailable if Angel One is not connected.
        """
        uid = self._uid(db)
        key = uid or ""
        with _RUNNING_LOCK:
            running = _RUNNING_SCANS.get(key)
            if running and running[1].is_alive():
                job = db.query(DailyScannerScanJob).filter(DailyScannerScanJob.job_id == running[0]).first()
                result = _job_dict(job) if job else {"job_id": running[0], "status": "RUNNING"}
                result["already_running"] = True
                return result

        fetcher = resolve_angel_candle_fetcher(db)

        active_q = db.query(DailyScannerInstrument.id).filter(DailyScannerInstrument.is_active == True)  # noqa: E712
        if uid:
            active_q = active_q.filter(DailyScannerInstrument.user_id == uid)
        if active_q.first() is None:
            from app.daily_scanner.universe import UniverseDiscoveryEngine
            UniverseDiscoveryEngine(user_id=uid).sync_universe(db)

        # Jobs left RUNNING by a previous process can never finish.
        self.reconcile_stale_jobs(db)

        job = self._create_job(db, target_date or _ist_now().date())
        db.commit()

        thread = threading.Thread(
            target=self._run_scan_thread,
            args=(uid, job.job_id, target_date, symbols_limit, fetcher),
            name=f"daily-scan-{job.job_id}",
            daemon=True,
        )
        with _RUNNING_LOCK:
            _RUNNING_SCANS[key] = (job.job_id, thread)
        thread.start()
        result = _job_dict(job)
        result["already_running"] = False
        return result

    def _run_scan_thread(
        self,
        uid: Optional[str],
        job_id: str,
        target_date: Optional[date],
        symbols_limit: Optional[int],
        fetcher: "AngelOneDailyCandleFetcher",
    ) -> None:
        from app import db as app_db

        try:
            with app_db.SessionLocal() as session:
                if uid:
                    session.info["user_id"] = uid
                job = session.query(DailyScannerScanJob).filter(DailyScannerScanJob.job_id == job_id).first()
                try:
                    self.run_daily_scan(
                        session,
                        target_date=target_date,
                        symbols_limit=symbols_limit,
                        candle_fetcher=fetcher,
                        job=job,
                    )
                except Exception as exc:
                    logger.exception("Daily scan job %s failed: %s", job_id, exc)
                    session.rollback()
                    job = session.query(DailyScannerScanJob).filter(DailyScannerScanJob.job_id == job_id).first()
                    if job:
                        job.status = "FAILED"
                        job.error_summary = str(exc)[:1000]
                        job.completed_at = datetime.now(timezone.utc)
                        session.commit()
        finally:
            with _RUNNING_LOCK:
                current = _RUNNING_SCANS.get(uid or "")
                if current and current[0] == job_id:
                    _RUNNING_SCANS.pop(uid or "", None)

    def _create_job(self, db: Session, scan_date: date) -> DailyScannerScanJob:
        job = DailyScannerScanJob(
            user_id=self._uid(db),
            job_id=f"JOB_DLY_{scan_date.strftime('%Y%m%d')}_{uuid.uuid4().hex[:8]}",
            scan_date=scan_date,
            total_eligible_stocks=0,
            total_equity_stocks=0,
            total_fno_stocks=0,
            scanned_stocks=0,
            pending_stocks=0,
            failed_stocks=0,
            setups_found=0,
            signals_generated=0,
            status="RUNNING",
            started_at=datetime.now(timezone.utc),
        )
        db.add(job)
        return job

    # ------------------------------------------------------------------
    # Core scan (real Angel One daily candles only)
    # ------------------------------------------------------------------
    def run_daily_scan(
        self,
        db: Session,
        target_date: Optional[date] = None,
        symbols_limit: Optional[int] = None,
        candle_fetcher: Optional["AngelOneDailyCandleFetcher"] = None,
        job: Optional[DailyScannerScanJob] = None,
    ) -> Dict[str, Any]:
        """
        Runs the daily chart pattern scan across all active universe instruments
        using real 1-Day candles from Angel One SmartAPI.
        """
        if candle_fetcher is None:
            candle_fetcher = resolve_angel_candle_fetcher(db)

        uid = self._uid(db)
        now_ist = _ist_now()
        now_utc = now_ist.astimezone(timezone.utc)
        today = now_ist.date()
        scan_date = target_date or today
        if scan_date > today:
            scan_date = today

        # Candle for scan_date is still forming while the session is open.
        forming_date: Optional[date] = None
        if scan_date == today and today.weekday() < 5 and MARKET_OPEN_IST <= now_ist.time() < MARKET_CLOSE_SETTLED_IST:
            forming_date = today
        last_close = _last_settled_close_utc(now_ist)

        query = db.query(DailyScannerInstrument).filter(DailyScannerInstrument.is_active == True)  # noqa: E712
        if uid:
            query = query.filter(DailyScannerInstrument.user_id == uid)
        query = query.order_by(DailyScannerInstrument.symbol.asc())
        if symbols_limit:
            query = query.limit(symbols_limit)
        instruments = query.all()

        total_eligible = len(instruments)
        eq_count = sum(1 for i in instruments if i.segment_category in ("NSE_EQ", "BOTH"))
        fno_count = sum(1 for i in instruments if i.is_fno_eligible)

        if job is None:
            job = self._create_job(db, scan_date)
        job.scan_date = scan_date
        job.total_eligible_stocks = total_eligible
        job.total_equity_stocks = eq_count
        job.total_fno_stocks = fno_count
        job.pending_stocks = total_eligible
        job.status = "RUNNING"

        symbols = [inst.symbol for inst in instruments]

        # Rebuild setups & signals from real candles (full scan clears everything,
        # including rows of instruments that are no longer in the universe).
        for model in (DailyScannerSignal, DailyScannerSetup):
            del_q = db.query(model)
            if uid:
                del_q = del_q.filter(model.user_id == uid)
            if symbols_limit:
                del_q = del_q.filter(model.symbol.in_(symbols or [""]))
            del_q.delete(synchronize_session=False)
        db.commit()

        # Previously fetched completed candles (reused when still fresh).
        stored: Dict[str, List[DailyScannerCandle]] = {}
        if symbols:
            cand_q = db.query(DailyScannerCandle)
            if uid:
                cand_q = cand_q.filter(DailyScannerCandle.user_id == uid)
            if symbols_limit:
                cand_q = cand_q.filter(DailyScannerCandle.symbol.in_(symbols))
            for c in cand_q.order_by(DailyScannerCandle.candle_date.asc()).all():
                stored.setdefault(c.symbol, []).append(c)

        def history_is_fresh(sym: str) -> bool:
            if scan_date != today:
                return False
            rows = [c for c in stored.get(sym, []) if c.is_completed]
            if not rows:
                return False
            fetched = max(_as_utc(c.created_at) for c in rows)
            return fetched >= last_close

        # Forming-day OHLC for instruments whose completed history is already fresh.
        forming_quotes: Dict[str, DailyCandle] = {}
        if forming_date is not None:
            quote_tokens = [i.instrument_token for i in instruments if history_is_fresh(i.symbol)]
            if quote_tokens:
                try:
                    forming_quotes = candle_fetcher.fetch_today_ohlc(quote_tokens, forming_date)
                except Exception as exc:
                    logger.warning("Daily scan: live OHLC quote fetch failed (%s); falling back to candle history.", exc)
                    forming_quotes = {}

        from_dt = datetime.combine(scan_date - timedelta(days=HISTORY_LOOKBACK_DAYS), time(9, 15))
        to_dt = now_ist.replace(tzinfo=None) if scan_date == today else datetime.combine(scan_date, time(15, 30))

        scanned = 0
        failed = 0
        setups_found = 0
        signals_gen = 0
        errors: List[str] = []
        latest_session: Optional[date] = None

        for idx, inst in enumerate(instruments, start=1):
            try:
                forming_candle: Optional[DailyCandle] = None
                if history_is_fresh(inst.symbol) and (forming_date is None or inst.instrument_token in forming_quotes):
                    completed = [
                        _to_daily(c) for c in stored.get(inst.symbol, [])
                        if c.is_completed and c.candle_date <= scan_date and c.candle_date != forming_date
                    ]
                    if forming_date is not None:
                        forming_candle = forming_quotes.get(inst.instrument_token)
                else:
                    fetched = candle_fetcher.fetch_daily_candles(inst.instrument_token, from_dt, to_dt)
                    fetched = [c for c in fetched if c.candle_date <= scan_date]
                    completed = [c for c in fetched if c.candle_date != forming_date]
                    if forming_date is not None:
                        forming_candle = next((c for c in fetched if c.candle_date == forming_date), None)
                    self._replace_candles(db, inst, completed, now_utc)

                candles = list(completed)
                if forming_candle is not None:
                    candles.append(forming_candle)

                state, created = self._evaluate_instrument(db, inst, candles, forming_date, now_utc)
                if candles and (latest_session is None or candles[-1].candle_date > latest_session):
                    latest_session = candles[-1].candle_date
                if state in (
                    DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED,
                    DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT,
                ):
                    setups_found += 1
                signals_gen += created
                scanned += 1
            except Exception as exc:
                logger.warning("Daily scan: %s failed: %s", inst.symbol, exc)
                failed += 1
                if len(errors) < 5:
                    errors.append(f"{inst.symbol}: {exc}")

            if idx % PROGRESS_COMMIT_EVERY == 0:
                job.scanned_stocks = scanned
                job.failed_stocks = failed
                job.pending_stocks = max(0, total_eligible - scanned - failed)
                job.setups_found = setups_found
                job.signals_generated = signals_gen
                db.commit()

        # A stock that did not trade in the latest session may still carry an older
        # breakout; keep only the latest session's BUY signals.
        if latest_session is not None:
            db.flush()
            old_q = db.query(DailyScannerSignal).filter(DailyScannerSignal.d3_date < latest_session)
            if uid:
                old_q = old_q.filter(DailyScannerSignal.user_id == uid)
            if symbols_limit:
                old_q = old_q.filter(DailyScannerSignal.symbol.in_(symbols or [""]))
            signals_gen = max(0, signals_gen - old_q.delete(synchronize_session=False))

        job.scanned_stocks = scanned
        job.pending_stocks = max(0, total_eligible - scanned - failed)
        job.failed_stocks = failed
        job.setups_found = setups_found
        job.signals_generated = signals_gen
        if total_eligible and failed == total_eligible:
            job.status = "FAILED"
        else:
            job.status = "COMPLETED" if failed == 0 else "COMPLETED_WITH_WARNINGS"
        job.error_summary = ("; ".join(errors))[:1000] if errors else None
        job.completed_at = datetime.now(timezone.utc)
        db.commit()

        logger.info(
            "Scan Job %s completed: %d scanned, %d setups, %d signals, %d failed",
            job.job_id, scanned, setups_found, signals_gen, failed
        )

        return {
            "job_id": job.job_id,
            "status": job.status,
            "total_eligible_stocks": total_eligible,
            "scanned_stocks": scanned,
            "pending_stocks": job.pending_stocks,
            "failed_stocks": failed,
            "setups_found": setups_found,
            "signals_generated": signals_gen,
            "scan_date": scan_date.isoformat(),
            "error_summary": job.error_summary,
        }

    def _replace_candles(
        self,
        db: Session,
        inst: DailyScannerInstrument,
        candles: List[DailyCandle],
        fetched_at: datetime,
    ) -> None:
        """Replaces the stored completed candles of a stock with freshly fetched ones."""
        uid = self._uid(db)
        del_q = db.query(DailyScannerCandle).filter(DailyScannerCandle.symbol == inst.symbol)
        if uid:
            del_q = del_q.filter(DailyScannerCandle.user_id == uid)
        del_q.delete(synchronize_session=False)
        for c in candles:
            db.add(DailyScannerCandle(
                user_id=uid,
                symbol=inst.symbol,
                instrument_token=inst.instrument_token,
                candle_date=c.candle_date,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
                is_completed=True,
                created_at=fetched_at,
            ))

    def _evaluate_instrument(
        self,
        db: Session,
        inst: DailyScannerInstrument,
        candles: List[DailyCandle],
        forming_date: Optional[date],
        now_utc: datetime,
    ) -> Tuple[DailyStrategyState, int]:
        """
        Replays the stock's real daily candles through the (unchanged) strategy
        engine. Completed candles are processed as completed; the still-forming
        candle of today is only used for the Day 3 breakout (high > D2_HIGH) and
        the stop-loss (low < D2_LOW) checks.
        Returns (final_state, signals_created).
        """
        engine = self.get_or_create_engine(inst.symbol, inst.instrument_token, db=db)
        engine.reset()
        local_signals: Dict[Tuple[str, date, date], DailyScannerSignal] = {}
        created: List[DailyScannerSignal] = []
        open_signal: Optional[DailyScannerSignal] = None

        candles = sorted(candles, key=lambda c: c.candle_date)
        for dc in candles:
            is_forming = forming_date is not None and dc.candle_date == forming_date
            if (
                engine.state in (
                    DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED,
                    DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT,
                )
                and engine.entry_trigger_level is not None
                and dc.high > engine.entry_trigger_level
            ):
                # 15:30 IST session close for completed days; now for today's live candle.
                ts = now_utc if is_forming else datetime.combine(dc.candle_date, time(10, 0), timezone.utc)
                _, sig_dict = engine.process_live_tick(dc.high, ts)
                if sig_dict:
                    sig_dict["d3_date"] = dc.candle_date
                    sig = self._save_signal(db, sig_dict, inst, auto_commit=False, existing_signals=local_signals)
                    if sig is not None and sig not in created:
                        created.append(sig)
                        open_signal = sig
                continue

            if is_forming:
                if engine.state in (
                    DailyStrategyState.FIRST_RED_DAY_CONFIRMED,
                    DailyStrategyState.WAITING_FOR_DAY_2,
                    DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED,
                    DailyStrategyState.DAY_2_HIGH_INVALIDATION_MONITORING,
                ):
                    # Rule 4: live Day 2 high above D1_HIGH invalidates immediately.
                    engine.process_live_tick(dc.high, now_utc)
                    if engine.state != DailyStrategyState.INVALIDATED:
                        engine.process_live_tick(dc.low, now_utc)
                if (
                    engine.state in (DailyStrategyState.BUY_SIGNAL_GENERATED, DailyStrategyState.SIGNAL_ACTIVE)
                    and engine.stop_loss_level is not None
                    and dc.low < engine.stop_loss_level
                ):
                    engine.process_live_tick(dc.low, now_utc)
                    self._mark_signal_stop_loss(open_signal, engine.status_message, dc.low, now_utc)
                    open_signal = None
                continue

            engine.process_completed_daily_candle(dc)
            if engine.state == DailyStrategyState.STOP_LOSS_TRIGGERED and open_signal is not None:
                self._mark_signal_stop_loss(open_signal, engine.status_message, dc.low, now_utc)
                open_signal = None

        # Only the BUY signals of the latest session (Day 3 breakout on the stock's
        # most recent candle) are kept; older breakouts are history, not today's signals.
        if candles:
            last = candles[-1]
            for sig in [s for s in created if s.d3_date < last.candle_date]:
                created.remove(sig)
                db.expunge(sig)
            for sig in created:
                sig.current_price = last.close
                if sig.entry_trigger_price:
                    sig.distance_from_trigger_pct = (
                        (last.close - sig.entry_trigger_price) / sig.entry_trigger_price * Decimal("100")
                    ).quantize(Decimal("0.01"))
                sig.last_verified_at = now_utc

        self._persist_setup_state_batch(db, engine, inst, None)
        return engine.state, len(created)

    @staticmethod
    def _mark_signal_stop_loss(
        sig: Optional[DailyScannerSignal], reason: str, price: Decimal, now_utc: datetime
    ) -> None:
        if sig is None:
            return
        sig.status = "STOP_LOSS_TRIGGERED"
        sig.status_reason = (reason or "Price fell below D2_LOW.")[:255]
        sig.current_price = price
        sig.last_verified_at = now_utc

    def process_live_tick(
        self,
        db: Session,
        symbol: str,
        price: Decimal,
        tick_time: Optional[datetime] = None,
    ) -> Optional[DailyScannerSignal]:
        """
        Processes an incoming live market tick against an active daily setup.
        If strict Day 3 breakout occurs: generates and saves a BUY SIGNAL.
        If SL breached: updates signal status to STOP_LOSS_TRIGGERED.
        NEVER PLACES ORDERS OR VIRTUAL TRADES.
        """
        uid = self._uid(db)
        q = db.query(DailyScannerInstrument).filter(DailyScannerInstrument.symbol == symbol)
        if uid:
            q = q.filter(DailyScannerInstrument.user_id == uid)
        inst = q.first()
        if not inst:
            return None

        engine = self.get_or_create_engine(inst.symbol, inst.instrument_token, db=db)

        # Restore state from DB if engine is idle
        if engine.state == DailyStrategyState.IDLE:
            sq = db.query(DailyScannerSetup).filter(DailyScannerSetup.symbol == symbol)
            if uid:
                sq = sq.filter(DailyScannerSetup.user_id == uid)
            setup_db = sq.order_by(desc(DailyScannerSetup.updated_at)).first()
            if setup_db:
                self._load_engine_from_setup_db(engine, setup_db)

        new_state, sig_dict = engine.process_live_tick(price, tick_time)

        # Persist updated setup state
        self._persist_setup_state(db, engine, inst)

        if sig_dict:
            return self._save_signal(db, sig_dict, inst, auto_commit=True)

        # If SL was triggered on active signal
        if new_state == DailyStrategyState.STOP_LOSS_TRIGGERED:
            as_q = db.query(DailyScannerSignal).filter(
                DailyScannerSignal.symbol == symbol,
                DailyScannerSignal.status.in_(["BUY_SIGNAL_GENERATED", "SIGNAL_ACTIVE"]),
            )
            if uid:
                as_q = as_q.filter(DailyScannerSignal.user_id == uid)
            active_sig = as_q.first()
            if active_sig:
                active_sig.status = "STOP_LOSS_TRIGGERED"
                active_sig.status_reason = f"Live price ({price}) dropped below D2_LOW ({active_sig.stop_loss_reference})."
                active_sig.current_price = price
                active_sig.last_verified_at = datetime.now(timezone.utc)
                db.commit()

        return None

    def _save_signal(
        self,
        db: Session,
        sig_dict: Dict[str, Any],
        inst: DailyScannerInstrument,
        auto_commit: bool = True,
        existing_signals: Optional[Dict[Tuple[str, date, date], DailyScannerSignal]] = None,
    ) -> Optional[DailyScannerSignal]:
        """Saves a confirmed BUY signal to the database."""
        uid = self._uid(db)
        symbol = inst.symbol
        sig_key = (symbol, sig_dict["d1_date"], sig_dict["d2_date"])

        if existing_signals is not None:
            if sig_key in existing_signals:
                logger.info("Signal already exists for %s on %s / %s. Skipping duplicate.", symbol, sig_dict["d1_date"], sig_dict["d2_date"])
                return existing_signals[sig_key]
        else:
            # Check for duplicate signal
            sig_q = db.query(DailyScannerSignal).filter(
                DailyScannerSignal.symbol == symbol,
                DailyScannerSignal.d1_date == sig_dict["d1_date"],
                DailyScannerSignal.d2_date == sig_dict["d2_date"],
            )
            if uid:
                sig_q = sig_q.filter(DailyScannerSignal.user_id == uid)
            existing_sig = sig_q.first()
            if existing_sig:
                logger.info("Signal already exists for %s on %s / %s. Skipping duplicate.", symbol, sig_dict["d1_date"], sig_dict["d2_date"])
                return existing_sig

        new_sig = DailyScannerSignal(
            user_id=uid,
            signal_id=sig_dict["signal_id"],
            symbol=symbol,
            trading_symbol=inst.trading_symbol,
            company_name=inst.company_name,
            instrument_token=inst.instrument_token,
            segment_category=inst.segment_category,
            strategy_version=STRATEGY_VERSION,
            signal_timestamp=sig_dict["signal_timestamp"],
            d1_date=sig_dict["d1_date"],
            d2_date=sig_dict["d2_date"],
            d3_date=sig_dict["d3_date"],
            d1_high=sig_dict["d1_high"],
            d1_low=sig_dict["d1_low"],
            d2_high=sig_dict["d2_high"],
            d2_low=sig_dict["d2_low"],
            entry_trigger_price=sig_dict["entry_trigger_price"],
            stop_loss_reference=sig_dict["stop_loss_reference"],
            current_price=sig_dict["current_price"],
            distance_from_trigger_pct=sig_dict["distance_from_trigger_pct"],
            status="BUY_SIGNAL_GENERATED",
            status_reason=str(sig_dict["status_reason"])[:255],
            data_source="ANGEL_ONE_SMARTAPI",
            last_verified_at=datetime.now(timezone.utc),
        )
        db.add(new_sig)

        # Audit log
        audit = DailyScannerAuditLog(
            user_id=uid,
            action="BUY_SIGNAL_GENERATED",
            symbol=symbol,
            details=json.dumps({
                "signal_id": sig_dict["signal_id"],
                "trigger_price": str(sig_dict["entry_trigger_price"]),
                "stop_loss": str(sig_dict["stop_loss_reference"]),
                "live_price": str(sig_dict["current_price"]),
                "note": "SIGNAL GENERATION ONLY - ABSOLUTELY NO ORDER PLACED",
            }),
        )
        db.add(audit)
        if existing_signals is not None:
            existing_signals[sig_key] = new_sig
        if auto_commit:
            db.commit()
        return new_sig

    def get_summary(self, db: Session) -> Dict[str, Any]:
        """Calculates dashboard summary metrics."""
        self.reconcile_stale_jobs(db)
        uid = self._uid(db)
        inst_query = db.query(DailyScannerInstrument).filter(DailyScannerInstrument.is_active == True)  # noqa: E712
        if uid:
            inst_query = inst_query.filter(DailyScannerInstrument.user_id == uid)
        total_eligible = inst_query.count()
        total_eq = inst_query.filter(DailyScannerInstrument.segment_category.in_(["NSE_EQ", "BOTH"])).count()
        total_fno = inst_query.filter(DailyScannerInstrument.is_fno_eligible == True).count()  # noqa: E712

        job_q = db.query(DailyScannerScanJob)
        if uid:
            job_q = job_q.filter(DailyScannerScanJob.user_id == uid)
        latest_job = job_q.order_by(desc(DailyScannerScanJob.started_at)).first()

        scanned_stocks = latest_job.scanned_stocks if latest_job else 0
        pending_stocks = latest_job.pending_stocks if latest_job else total_eligible
        failed_stocks = latest_job.failed_stocks if latest_job else 0
        last_scan_time = latest_job.completed_at if latest_job else None

        # Setup counts
        setup_q = db.query(DailyScannerSetup).filter(
            DailyScannerSetup.state.in_([
                DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED.value,
                DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT.value,
            ])
        )
        if uid:
            setup_q = setup_q.filter(DailyScannerSetup.user_id == uid)
        valid_setups = setup_q.count()

        exp_q = db.query(DailyScannerSetup).filter(
            DailyScannerSetup.state == DailyStrategyState.EXPIRED.value
        )
        if uid:
            exp_q = exp_q.filter(DailyScannerSetup.user_id == uid)
        expired_setups = exp_q.count()

        # Signal counts
        sig_query = db.query(DailyScannerSignal)
        if uid:
            sig_query = sig_query.filter(DailyScannerSignal.user_id == uid)
        buy_signals = sig_query.filter(DailyScannerSignal.status == "BUY_SIGNAL_GENERATED").count()
        active_signals = sig_query.filter(DailyScannerSignal.status == "SIGNAL_ACTIVE").count()
        sl_triggered = sig_query.filter(DailyScannerSignal.status == "STOP_LOSS_TRIGGERED").count()

        # Check live feed state
        from app.market_data.angel_one_feed import angel_one_feed
        live_connected = getattr(angel_one_feed, "connected", False)

        return {
            "total_eligible_stocks": total_eligible,
            "total_equity_stocks": total_eq,
            "total_fno_stocks": total_fno,
            "scanned_stocks": scanned_stocks,
            "pending_stocks": pending_stocks,
            "failed_stocks": failed_stocks,
            "valid_setups_count": valid_setups,
            "buy_signals_count": buy_signals,
            "active_signals_count": active_signals,
            "sl_triggered_count": sl_triggered,
            "expired_setups_count": expired_setups,
            "last_completed_scan_time": last_scan_time,
            "live_feed_connected": live_connected,
            "strategy_version": STRATEGY_VERSION,
            "execution_capability": "SIGNAL_GENERATION_ONLY (NO TRADING / NO ORDERS)",
            "scan_status": latest_job.status if latest_job else None,
            "scan_error": latest_job.error_summary if latest_job else None,
        }

    def _persist_setup_state_batch(
        self,
        db: Session,
        engine: DailyThreeCandleEngine,
        inst: DailyScannerInstrument,
        setup: Optional[DailyScannerSetup] = None,
    ) -> None:
        """Batch-optimized setup upsert using preloaded setup row."""
        now = datetime.now(timezone.utc)
        uid = self._uid(db)
        if not setup:
            setup = DailyScannerSetup(
                user_id=uid,
                fingerprint=engine.fingerprint,
                symbol=engine.symbol,
                instrument_token=engine.instrument_token,
                strategy_version=engine.strategy_version,
                state=engine.state.value,
                status_message=engine.status_message,
                d1_date=engine.d1.candle_date if engine.d1 else None,
                d1_open=engine.d1.open if engine.d1 else None,
                d1_high=engine.d1.high if engine.d1 else None,
                d1_low=engine.d1.low if engine.d1 else None,
                d1_close=engine.d1.close if engine.d1 else None,
                d1_volume=engine.d1.volume if engine.d1 else None,
                d2_date=engine.d2.candle_date if engine.d2 else None,
                d2_open=engine.d2.open if engine.d2 else None,
                d2_high=engine.d2.high if engine.d2 else None,
                d2_low=engine.d2.low if engine.d2 else None,
                d2_close=engine.d2.close if engine.d2 else None,
                d2_volume=engine.d2.volume if engine.d2 else None,
                d2_low_broken=engine.d2_low_broken,
                d2_high_breached=engine.d2_high_breached,
                entry_trigger_level=engine.entry_trigger_level,
                stop_loss_level=engine.stop_loss_level,
                d3_date=engine.d3_date,
                d3_breakout_triggered=engine.d3_breakout_triggered,
                data_source="ANGEL_ONE_SMARTAPI",
                last_verified_at=now,
            )
            db.add(setup)
        else:
            setup.fingerprint = engine.fingerprint
            setup.state = engine.state.value
            setup.status_message = engine.status_message
            setup.d1_date = engine.d1.candle_date if engine.d1 else None
            setup.d1_open = engine.d1.open if engine.d1 else None
            setup.d1_high = engine.d1.high if engine.d1 else None
            setup.d1_low = engine.d1.low if engine.d1 else None
            setup.d1_close = engine.d1.close if engine.d1 else None
            setup.d1_volume = engine.d1.volume if engine.d1 else None
            setup.d2_date = engine.d2.candle_date if engine.d2 else None
            setup.d2_open = engine.d2.open if engine.d2 else None
            setup.d2_high = engine.d2.high if engine.d2 else None
            setup.d2_low = engine.d2.low if engine.d2 else None
            setup.d2_close = engine.d2.close if engine.d2 else None
            setup.d2_volume = engine.d2.volume if engine.d2 else None
            setup.d2_low_broken = engine.d2_low_broken
            setup.d2_high_breached = engine.d2_high_breached
            setup.entry_trigger_level = engine.entry_trigger_level
            setup.stop_loss_level = engine.stop_loss_level
            setup.d3_date = engine.d3_date
            setup.d3_breakout_triggered = engine.d3_breakout_triggered
            setup.last_verified_at = now

    def _persist_setup_state(self, db: Session, engine: DailyThreeCandleEngine, inst: DailyScannerInstrument) -> None:
        """Upserts setup state to database."""
        uid = self._uid(db)
        sq = db.query(DailyScannerSetup).filter(DailyScannerSetup.symbol == engine.symbol)
        if uid:
            sq = sq.filter(DailyScannerSetup.user_id == uid)
        setup = sq.first()
        now = datetime.now(timezone.utc)
        if not setup:
            setup = DailyScannerSetup(
                user_id=uid,
                fingerprint=engine.fingerprint,
                symbol=engine.symbol,
                instrument_token=engine.instrument_token,
                strategy_version=engine.strategy_version,
                state=engine.state.value,
                status_message=engine.status_message,
                d1_date=engine.d1.candle_date if engine.d1 else None,
                d1_open=engine.d1.open if engine.d1 else None,
                d1_high=engine.d1.high if engine.d1 else None,
                d1_low=engine.d1.low if engine.d1 else None,
                d1_close=engine.d1.close if engine.d1 else None,
                d1_volume=engine.d1.volume if engine.d1 else None,
                d2_date=engine.d2.candle_date if engine.d2 else None,
                d2_open=engine.d2.open if engine.d2 else None,
                d2_high=engine.d2.high if engine.d2 else None,
                d2_low=engine.d2.low if engine.d2 else None,
                d2_close=engine.d2.close if engine.d2 else None,
                d2_volume=engine.d2.volume if engine.d2 else None,
                d2_low_broken=engine.d2_low_broken,
                d2_high_breached=engine.d2_high_breached,
                entry_trigger_level=engine.entry_trigger_level,
                stop_loss_level=engine.stop_loss_level,
                d3_date=engine.d3_date,
                d3_breakout_triggered=engine.d3_breakout_triggered,
                data_source="ANGEL_ONE_SMARTAPI",
                last_verified_at=now,
            )
            db.add(setup)
        else:
            setup.fingerprint = engine.fingerprint
            setup.state = engine.state.value
            setup.status_message = engine.status_message
            setup.d1_date = engine.d1.candle_date if engine.d1 else None
            setup.d1_open = engine.d1.open if engine.d1 else None
            setup.d1_high = engine.d1.high if engine.d1 else None
            setup.d1_low = engine.d1.low if engine.d1 else None
            setup.d1_close = engine.d1.close if engine.d1 else None
            setup.d1_volume = engine.d1.volume if engine.d1 else None
            setup.d2_date = engine.d2.candle_date if engine.d2 else None
            setup.d2_open = engine.d2.open if engine.d2 else None
            setup.d2_high = engine.d2.high if engine.d2 else None
            setup.d2_low = engine.d2.low if engine.d2 else None
            setup.d2_close = engine.d2.close if engine.d2 else None
            setup.d2_volume = engine.d2.volume if engine.d2 else None
            setup.d2_low_broken = engine.d2_low_broken
            setup.d2_high_breached = engine.d2_high_breached
            setup.entry_trigger_level = engine.entry_trigger_level
            setup.stop_loss_level = engine.stop_loss_level
            setup.d3_date = engine.d3_date
            setup.d3_breakout_triggered = engine.d3_breakout_triggered
            setup.last_verified_at = now
        db.commit()

    def _load_engine_from_setup_db(self, engine: DailyThreeCandleEngine, setup_db: DailyScannerSetup) -> None:
        """Hydrates in-memory engine from persisted setup record."""
        try:
            engine.state = DailyStrategyState(setup_db.state)
        except ValueError:
            engine.state = DailyStrategyState.IDLE
        engine.status_message = setup_db.status_message
        if setup_db.d1_date and setup_db.d1_open and setup_db.d1_high and setup_db.d1_low and setup_db.d1_close:
            engine.d1 = DailyCandle(
                candle_date=setup_db.d1_date,
                open=setup_db.d1_open,
                high=setup_db.d1_high,
                low=setup_db.d1_low,
                close=setup_db.d1_close,
                volume=setup_db.d1_volume or 0,
            )
        if setup_db.d2_date and setup_db.d2_open and setup_db.d2_high and setup_db.d2_low and setup_db.d2_close:
            engine.d2 = DailyCandle(
                candle_date=setup_db.d2_date,
                open=setup_db.d2_open,
                high=setup_db.d2_high,
                low=setup_db.d2_low,
                close=setup_db.d2_close,
                volume=setup_db.d2_volume or 0,
            )
        engine.d2_low_broken = setup_db.d2_low_broken
        engine.d2_high_breached = setup_db.d2_high_breached
        engine.entry_trigger_level = setup_db.entry_trigger_level
        engine.stop_loss_level = setup_db.stop_loss_level
        engine.d3_breakout_triggered = setup_db.d3_breakout_triggered
