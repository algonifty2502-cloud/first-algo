import calendar
import json
import logging
import os
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.options.models import (
    OptionContractRecord,
    OptionMasterEntryRecord,
    OptionMasterSnapshotRecord,
    SelectedInstrumentRecord,
)
from app.options.schemas import ExpiryOption

logger = logging.getLogger(__name__)
MARKET_TZ = ZoneInfo("Asia/Kolkata")
INSTRUMENTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nfo_nifty_instruments.json")


class LiveNiftyOptionService:
    """
    Service managing real Angel One SmartAPI NIFTY options instruments,
    live market expiries, strike chains, and real contract selection.
    Zero synthetic or dummy contracts.
    """

    def __init__(self) -> None:
        self._instruments: list[dict] = []
        self._by_expiry: dict[str, list[dict]] = {}
        self._by_symbol: dict[str, dict] = {}
        self._by_token: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if os.path.exists(INSTRUMENTS_FILE):
            try:
                with open(INSTRUMENTS_FILE, "r", encoding="utf-8") as f:
                    self._instruments = json.load(f)
                for item in self._instruments:
                    exp = item.get("expiry_date", "")
                    if exp:
                        self._by_expiry.setdefault(exp, []).append(item)
                    sym = item.get("symbol", "")
                    if sym:
                        self._by_symbol[sym] = item
                    tok = str(item.get("token", ""))
                    if tok:
                        self._by_token[tok] = item
                logger.info(
                    "LiveNiftyOptionService loaded %d real Angel One NIFTY options contracts across %d expiries.",
                    len(self._instruments),
                    len(self._by_expiry),
                )
            except Exception as e:
                logger.error("Failed to load real NIFTY options instruments: %s", e)

    def replace_instruments(self, rows: list[dict]) -> None:
        """Switch to a newly read contract list. Contracts of the old list stay findable by symbol and
        token (an open position or today's records may still use them) but are no longer offered."""
        by_expiry: dict[str, list[dict]] = {}
        by_symbol, by_token = dict(self._by_symbol), dict(self._by_token)
        for item in rows:
            by_expiry.setdefault(item["expiry_date"], []).append(item)
            by_symbol[item["symbol"]] = item
            by_token[str(item["token"])] = item
        self._instruments, self._by_expiry, self._by_symbol, self._by_token = rows, by_expiry, by_symbol, by_token

    def nearest_expiry(self, today: Optional[date] = None) -> Optional[date]:
        day = (today or datetime.now(MARKET_TZ).date()).isoformat()
        coming = [e for e in self._by_expiry if e >= day]
        return date.fromisoformat(min(coming)) if coming else None

    def get_live_expiries(self, count: int = 10) -> list[ExpiryOption]:
        """Returns real Angel One SmartAPI NIFTY options market expiries."""
        today = datetime.now(MARKET_TZ).date()
        today_str = today.strftime("%Y-%m-%d")

        valid_expiries = [e for e in sorted(self._by_expiry.keys()) if e >= today_str]
        if not valid_expiries:
            valid_expiries = sorted(self._by_expiry.keys())[:count]
        else:
            valid_expiries = valid_expiries[:count]

        result: list[ExpiryOption] = []
        for idx, exp_str in enumerate(valid_expiries):
            exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
            days_left = max(0, (exp_date - today).days)
            display = exp_date.strftime("%d %b %Y")

            # Check if next week changes month -> Monthly expiry
            next_week = exp_date + timedelta(days=7)
            is_monthly = next_week.month != exp_date.month
            exp_type = "MONTHLY" if is_monthly else "WEEKLY"
            label = f"{display} ({'Monthly' if is_monthly else 'Weekly'})"

            result.append(
                ExpiryOption(
                    date=exp_str,
                    display=display,
                    label=label,
                    type=exp_type,
                    days_to_expiry=days_left,
                    is_current=(idx == 0),
                    underlying="NIFTY",
                )
            )
        return result

    def get_contracts_for_expiry(self, expiry_date: str, option_type: str = "CE") -> list[dict]:
        """Returns all real strike contracts for a given expiry and option type."""
        items = self._by_expiry.get(expiry_date, [])
        filtered = [i for i in items if i.get("option_type") == option_type]
        filtered.sort(key=lambda x: x["strike"])
        return filtered

    def get_instrument_by_symbol(self, symbol: str) -> Optional[dict]:
        return self._by_symbol.get(symbol)

    def get_instrument_by_token(self, token: str) -> Optional[dict]:
        return self._by_token.get(str(token))

    def find_nearest_contract(
        self, strike: float, expiry_date: str, option_type: str = "CE"
    ) -> Optional[dict]:
        """Finds the real Angel One contract matching strike and expiry."""
        contracts = self.get_contracts_for_expiry(expiry_date, option_type)
        if not contracts:
            # Try nearest non-expired available expiry if given expiry has no matching contracts
            today_str = datetime.now(MARKET_TZ).date().strftime("%Y-%m-%d")
            future_exps = [e for e in sorted(self._by_expiry.keys()) if e >= today_str]
            fallback_list = future_exps or sorted(self._by_expiry.keys())
            if fallback_list:
                contracts = self.get_contracts_for_expiry(fallback_list[0], option_type)
        if not contracts:
            return None

        # Exact match
        for c in contracts:
            if abs(c["strike"] - strike) < 0.01:
                return c

        # Nearest
        contracts.sort(key=lambda c: abs(c["strike"] - strike))
        return contracts[0]

    def select_real_live_contract(
        self,
        db: Session,
        user_id: Optional[str],
        strike: float,
        expiry_date: str,
        option_type: str = "CE",
        lot_count: int = 1,
    ) -> tuple[str, str, dict]:
        """
        Persists and activates a real Angel One NIFTY option contract for the user session.
        Returns: (snapshot_id, trading_symbol, instrument_dict)
        """
        inst = self.find_nearest_contract(strike, expiry_date, option_type)
        if not inst:
            raise ValueError(f"No Angel One contract found for NIFTY strike {strike} expiry {expiry_date}")

        trading_symbol = inst["symbol"]
        token = inst["token"]
        lot_size = inst.get("lotsize", 65)
        strike_val = Decimal(str(inst["strike"]))
        exp_date = datetime.strptime(inst["expiry_date"], "%Y-%m-%d").date()

        # 1. Upsert OptionContractRecord
        existing_contract = db.get(OptionContractRecord, trading_symbol)
        if not existing_contract:
            contract_rec = OptionContractRecord(
                instrument_identifier=trading_symbol,
                underlying="NIFTY",
                segment="OPTIONS",
                option_type=option_type,
                strike_price=strike_val,
                expiry=exp_date,
                source="angel_one",
            )
            db.add(contract_rec)
            db.flush()

        # 2. Create Snapshot
        snapshot_id = uuid4().hex[:32]
        snapshot = OptionMasterSnapshotRecord(
            user_id=user_id,
            snapshot_id=snapshot_id,
            reference_spot=strike_val,
            strike_step=Decimal("50.00"),
            lot_size=lot_size * lot_count,
            expiry=exp_date,
        )
        db.add(snapshot)
        db.flush()

        # 3. Create Entry
        entry = OptionMasterEntryRecord(
            user_id=user_id,
            snapshot_id=snapshot_id,
            instrument_identifier=trading_symbol,
            is_atm=True,
        )
        db.add(entry)
        db.flush()

        # 4. Update SelectedInstrumentRecord for this user's session
        today = datetime.now(MARKET_TZ).date()
        sel_stmt = select(SelectedInstrumentRecord).where(
            SelectedInstrumentRecord.session_date == today
        )
        if user_id:
            sel_stmt = sel_stmt.where(SelectedInstrumentRecord.user_id == user_id)
        else:
            sel_stmt = sel_stmt.where(SelectedInstrumentRecord.user_id.is_(None))
        sel = db.scalar(sel_stmt)

        if sel is None:
            sel = SelectedInstrumentRecord(
                user_id=user_id,
                session_date=today,
                snapshot_id=snapshot_id,
                instrument_identifier=trading_symbol,
                algo_locked=False,
            )
            db.add(sel)
        else:
            if sel.algo_locked:
                raise ValueError("Selected contract is locked while the algorithm is running")
            sel.snapshot_id = snapshot_id
            sel.instrument_identifier = trading_symbol
            sel.selected_at = datetime.now(MARKET_TZ)

        db.commit()

        # 5. Automatically subscribe token to live Angel One WebSocket feed
        try:
            from app.market_data.angel_one_feed import angel_one_feed, MODE_LTP
            if angel_one_feed._running:
                angel_one_feed.subscribe(token, exchange_type=2, mode=MODE_LTP)
                logger.info("Subscribed live option token %s (%s) to Angel One WebSocket", token, trading_symbol)
        except Exception as exc:
            logger.warning("Could not auto-subscribe option token %s: %s", token, exc)

        return snapshot_id, trading_symbol, inst


live_option_service = LiveNiftyOptionService()
