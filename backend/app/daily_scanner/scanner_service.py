"""
Scanner Service orchestrating daily pattern detection across the NSE universe.
Strictly SIGNAL GENERATION ONLY.
Zero execution capabilities.
"""
import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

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


class DailyScannerService:
    """
    Coordinates daily data retrieval, pattern scanning, and signal generation.
    """

    def __init__(self, user_id: str | None = None) -> None:
        self.user_id = user_id
        # In-memory registry of active stock engines for real-time tick evaluation
        self._active_engines: Dict[str, DailyThreeCandleEngine] = {}

    def _uid(self, db: Session) -> Optional[str]:
        return self.user_id or db.info.get("user_id")

    def get_or_create_engine(self, symbol: str, instrument_token: str, db: Optional[Session] = None) -> DailyThreeCandleEngine:
        uid = self._uid(db) if db else self.user_id
        if symbol not in self._active_engines:
            self._active_engines[symbol] = DailyThreeCandleEngine(
                symbol=symbol,
                instrument_token=instrument_token,
                user_id=uid,
            )
        return self._active_engines[symbol]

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

    def run_daily_scan(
        self,
        db: Session,
        target_date: Optional[date] = None,
        symbols_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Runs daily chart pattern scan across all active universe instruments.
        """
        scan_date = target_date or date.today()
        job_id = f"JOB_DLY_{scan_date.strftime('%Y%m%d')}_{uuid.uuid4().hex[:8]}"

        # Query all active instruments
        query = db.query(DailyScannerInstrument).filter(
            DailyScannerInstrument.is_active == True,
        )
        if symbols_limit:
            query = query.limit(symbols_limit)
        instruments = query.all()

        total_eligible = len(instruments)
        eq_count = sum(1 for i in instruments if i.segment_category in ("NSE_EQ", "BOTH"))
        fno_count = sum(1 for i in instruments if i.segment_category in ("NSE_FNO", "BOTH"))

        # Create scan job record
        job = DailyScannerScanJob(
            user_id=self._uid(db),
            job_id=job_id,
            scan_date=scan_date,
            total_eligible_stocks=total_eligible,
            total_equity_stocks=eq_count,
            total_fno_stocks=fno_count,
            scanned_stocks=0,
            pending_stocks=total_eligible,
            failed_stocks=0,
            setups_found=0,
            signals_generated=0,
            status="RUNNING",
        )
        db.add(job)
        db.commit()

        symbols = [inst.symbol for inst in instruments]
        candles_by_symbol: Dict[str, List[DailyScannerCandle]] = {}
        setups_by_symbol: Dict[str, DailyScannerSetup] = {}

        if symbols:
            all_candles = (
                db.query(DailyScannerCandle)
                .filter(
                    DailyScannerCandle.symbol.in_(symbols),
                )
                .order_by(DailyScannerCandle.candle_date.asc())
                .all()
            )
            for c in all_candles:
                candles_by_symbol.setdefault(c.symbol, []).append(c)

            all_setups = (
                db.query(DailyScannerSetup)
                .filter(
                    DailyScannerSetup.symbol.in_(symbols),
                )
                .all()
            )
            for s in all_setups:
                setups_by_symbol[s.symbol] = s

        scanned = 0
        failed = 0
        setups_found = 0
        signals_gen = 0

        for inst in instruments:
            try:
                # 1. Fetch historical daily candles for this instrument from preloaded batch
                candles_db = candles_by_symbol.get(inst.symbol, [])

                if len(candles_db) < 2:
                    scanned += 1
                    continue

                engine = self.get_or_create_engine(inst.symbol, inst.instrument_token)
                engine.reset()

                # Process completed candles
                for c_rec in candles_db:
                    dc = DailyCandle(
                        candle_date=c_rec.candle_date,
                        open=c_rec.open,
                        high=c_rec.high,
                        low=c_rec.low,
                        close=c_rec.close,
                        volume=c_rec.volume,
                    )
                    engine.process_completed_daily_candle(dc)

                # Persist setup state using preloaded map
                self._persist_setup_state_batch(db, engine, inst, setups_by_symbol.get(inst.symbol))

                if engine.state in (
                    DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED,
                    DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT,
                ):
                    setups_found += 1

                elif engine.state in (
                    DailyStrategyState.BUY_SIGNAL_GENERATED,
                    DailyStrategyState.SIGNAL_ACTIVE,
                ):
                    signals_gen += 1

                scanned += 1

            except Exception as exc:
                logger.exception("Error scanning stock %s: %s", inst.symbol, exc)
                failed += 1

        # Finalize scan job
        job.scanned_stocks = scanned
        job.pending_stocks = max(0, total_eligible - scanned - failed)
        job.failed_stocks = failed
        job.setups_found = setups_found
        job.signals_generated = signals_gen
        job.status = "COMPLETED" if failed == 0 else "COMPLETED_WITH_WARNINGS"
        job.completed_at = datetime.now(timezone.utc)
        db.commit()

        logger.info(
            "Scan Job %s completed: %d scanned, %d setups, %d signals, %d failed",
            job_id, scanned, setups_found, signals_gen, failed
        )

        return {
            "job_id": job_id,
            "status": job.status,
            "total_eligible_stocks": total_eligible,
            "scanned_stocks": scanned,
            "pending_stocks": job.pending_stocks,
            "failed_stocks": failed,
            "setups_found": setups_found,
            "signals_generated": signals_gen,
            "scan_date": scan_date.isoformat(),
        }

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
                status_reason=sig_dict["status_reason"],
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
            db.commit()
            return new_sig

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

    def get_summary(self, db: Session) -> Dict[str, Any]:
        """Calculates dashboard summary metrics."""
        uid = self._uid(db)
        inst_query = db.query(DailyScannerInstrument)
        if uid:
            inst_query = inst_query.filter(DailyScannerInstrument.user_id == uid)
        total_eligible = inst_query.count()
        total_eq = inst_query.filter(DailyScannerInstrument.segment_category.in_(["NSE_EQ", "BOTH"])).count()
        total_fno = inst_query.filter(DailyScannerInstrument.segment_category.in_(["NSE_FNO", "BOTH"])).count()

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
            if engine.d1:
                setup.d1_date = engine.d1.candle_date
                setup.d1_open = engine.d1.open
                setup.d1_high = engine.d1.high
                setup.d1_low = engine.d1.low
                setup.d1_close = engine.d1.close
                setup.d1_volume = engine.d1.volume
            if engine.d2:
                setup.d2_date = engine.d2.candle_date
                setup.d2_open = engine.d2.open
                setup.d2_high = engine.d2.high
                setup.d2_low = engine.d2.low
                setup.d2_close = engine.d2.close
                setup.d2_volume = engine.d2.volume
            setup.d2_low_broken = engine.d2_low_broken
            setup.d2_high_breached = engine.d2_high_breached
            setup.entry_trigger_level = engine.entry_trigger_level
            setup.stop_loss_level = engine.stop_loss_level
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
            if engine.d1:
                setup.d1_date = engine.d1.candle_date
                setup.d1_open = engine.d1.open
                setup.d1_high = engine.d1.high
                setup.d1_low = engine.d1.low
                setup.d1_close = engine.d1.close
                setup.d1_volume = engine.d1.volume
            if engine.d2:
                setup.d2_date = engine.d2.candle_date
                setup.d2_open = engine.d2.open
                setup.d2_high = engine.d2.high
                setup.d2_low = engine.d2.low
                setup.d2_close = engine.d2.close
                setup.d2_volume = engine.d2.volume
            setup.d2_low_broken = engine.d2_low_broken
            setup.d2_high_breached = engine.d2_high_breached
            setup.entry_trigger_level = engine.entry_trigger_level
            setup.stop_loss_level = engine.stop_loss_level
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
