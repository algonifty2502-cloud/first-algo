"""
Universe discovery and synchronization module for Daily Chart Pattern Scanner.

The universe is built ONLY from the official Angel One SmartAPI instrument
master (OpenAPIScripMaster.json). There is no built-in / seed / demo stock
list: if the master cannot be downloaded and no previously downloaded copy
exists, synchronization fails with a clear error instead of inventing data.

Rules applied to the master:
  - NSE Equity: exch_seg == "NSE", plain instrument (instrumenttype == "")
    and EQ series (symbol ends with "-EQ"). ETFs / index funds / gilt and
    liquid funds that also trade in the EQ series are excluded.
  - NSE F&O underlyings: distinct `name` of NFO stock options (OPTSTK),
    excluding exchange test symbols. Index derivatives are never included.
"""
import json
import logging
import os
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from app.daily_scanner.models import DailyScannerInstrument, DailyScannerAuditLog

logger = logging.getLogger(__name__)

ANGEL_ONE_SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
# Compact cache of the parsed universe from the last successful download.
CACHE_FILE_PATH = os.path.join(os.path.dirname(__file__), "scrip_master_universe_cache.json")
CACHE_MAX_AGE_SECONDS = 20 * 60 * 60
DOWNLOAD_TIMEOUT_SECONDS = 90

# Index underlyings to strictly exclude from Stock F&O universe
EXCLUDED_INDEX_UNDERLYINGS = {
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "NIFTYNXT50",
    "NIFTYIT",
    "SENSEX",
    "BANKEX",
}

# Symbol fragments that identify ETFs / index funds / gilt & liquid funds
# listed in the NSE EQ series (e.g. NIFTYBEES, GOLDETF, LIQUIDBEES, SBI10YGILT).
NON_EQUITY_SYMBOL_TOKENS = ("ETF", "BEES", "NIFTY", "SENSEX", "LIQUID", "GILT", "GSEC")


class UniverseSyncError(RuntimeError):
    """Raised when the real instrument master is unavailable."""


def is_eligible_equity_symbol(symbol: str, name: str = "") -> bool:
    """
    Validates whether an EQ-series symbol is a genuine listed stock
    (not an ETF, index fund, gilt or liquid fund).
    """
    sym = symbol.upper().strip().removesuffix("-EQ")
    if not sym:
        return False
    if any(token in sym for token in NON_EQUITY_SYMBOL_TOKENS):
        return False
    if not sym.replace("&", "").replace("-", "").isalnum():
        return False
    return True


def _tick_size_rupees(raw: Any) -> Decimal:
    """Angel One publishes tick_size in paise (e.g. "5.000000" = Rs 0.05)."""
    try:
        paise = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return Decimal("0.05")
    if paise <= 0:
        return Decimal("0.05")
    return (paise / Decimal("100")).quantize(Decimal("0.0001"))


def _int(raw: Any, default: int = 1) -> int:
    try:
        return int(float(str(raw)))
    except (TypeError, ValueError):
        return default


def parse_scrip_master(raw_items: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """
    Extracts (equities, fno_lot_sizes) from raw Angel One master rows.
    equities: symbol -> {symbol, trading_symbol, company_name, token, tick_size}
    fno_lot_sizes: underlying symbol -> F&O lot size
    """
    equities: Dict[str, Dict[str, Any]] = {}
    fno: Dict[str, int] = {}
    for item in raw_items:
        exch = str(item.get("exch_seg", "")).upper()
        inst_type = str(item.get("instrumenttype", "")).upper()
        symbol = str(item.get("symbol", "")).strip().upper()
        name = str(item.get("name", "")).strip().upper()
        token = str(item.get("token", "")).strip()
        if not symbol or not token:
            continue

        if exch == "NFO" and inst_type == "OPTSTK":
            if name and name not in EXCLUDED_INDEX_UNDERLYINGS and "NSETEST" not in name:
                fno.setdefault(name, _int(item.get("lotsize"), 1))
        elif exch == "NSE" and inst_type == "" and symbol.endswith("-EQ"):
            clean_sym = symbol.removesuffix("-EQ")
            if is_eligible_equity_symbol(clean_sym):
                equities[clean_sym] = {
                    "symbol": clean_sym,
                    "trading_symbol": symbol,
                    "company_name": name or clean_sym,
                    "token": token,
                    "tick_size": str(_tick_size_rupees(item.get("tick_size"))),
                }
    return equities, fno


class UniverseDiscoveryEngine:
    """
    Discovers, deduplicates, and manages the market universe for Daily Pattern Scanner.
    Combines:
      - All eligible NSE listed equity stocks
      - All NSE individual stock F&O underlyings
    """

    def __init__(self, user_id: str | None = None) -> None:
        self.user_id = user_id

    def sync_universe(self, db: Session, force_download: bool = False) -> Dict[str, Any]:
        """
        Synchronizes the universe from the real Angel One instrument master.
        Instruments that are no longer present in the master are deactivated.
        Raises UniverseSyncError if no real master data is available.
        """
        equities, fno, source = self._load_universe(force_download=force_download)
        if not equities:
            raise UniverseSyncError("Angel One instrument master returned no NSE equity instruments.")

        uid = db.info.get("user_id") or self.user_id
        now = datetime.now(timezone.utc)

        query = db.query(DailyScannerInstrument)
        if uid:
            query = query.filter(DailyScannerInstrument.user_id == uid)
        existing_map = {row.symbol: row for row in query.all()}

        total_fno_count = 0
        for sym, data in equities.items():
            is_fno = sym in fno
            if is_fno:
                total_fno_count += 1
            category = "BOTH" if is_fno else "NSE_EQ"
            lot_size = fno.get(sym, 1) if is_fno else 1
            tick_size = Decimal(str(data["tick_size"]))

            existing = existing_map.get(sym)
            if existing:
                existing.trading_symbol = data["trading_symbol"]
                existing.company_name = data["company_name"]
                existing.instrument_token = data["token"]
                existing.exchange = "NSE"
                existing.segment_category = category
                existing.is_fno_eligible = is_fno
                existing.lot_size = lot_size
                existing.tick_size = tick_size
                existing.is_active = True
                existing.last_synced_at = now
            else:
                db.add(DailyScannerInstrument(
                    user_id=uid,
                    symbol=sym,
                    trading_symbol=data["trading_symbol"],
                    company_name=data["company_name"],
                    instrument_token=data["token"],
                    exchange="NSE",
                    segment_category=category,
                    lot_size=lot_size,
                    tick_size=tick_size,
                    is_fno_eligible=is_fno,
                    is_active=True,
                    last_synced_at=now,
                ))

        # Anything not in the real master (delisted / renamed / legacy rows) is deactivated.
        deactivated = 0
        for sym, row in existing_map.items():
            if sym not in equities and row.is_active:
                row.is_active = False
                deactivated += 1

        total_eq_count = len(equities)
        db.add(DailyScannerAuditLog(
            user_id=uid,
            action="UNIVERSE_SYNC",
            symbol=None,
            details=json.dumps({
                "total_unique_stocks": total_eq_count,
                "total_equity": total_eq_count,
                "total_fno": total_fno_count,
                "deactivated": deactivated,
                "source": source,
                "timestamp": now.isoformat(),
            }),
        ))
        db.commit()

        logger.info(
            "Daily Scanner Universe Sync completed from %s: %d unique stocks (EQ: %d, FNO: %d, deactivated: %d)",
            source, total_eq_count, total_eq_count, total_fno_count, deactivated,
        )

        return {
            "success": True,
            "total_unique_stocks": total_eq_count,
            "total_equity_stocks": total_eq_count,
            "total_fno_stocks": total_fno_count,
            "deactivated_stocks": deactivated,
            "source": source,
            "last_synced_at": now.isoformat(),
        }

    # ------------------------------------------------------------------
    # Master loading
    # ------------------------------------------------------------------
    def _load_universe(self, force_download: bool = False) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int], str]:
        cached = self._read_cache()
        if cached and not force_download and cached[2] < CACHE_MAX_AGE_SECONDS:
            return cached[0], cached[1], "ANGEL_ONE_OPENAPI_SCRIP_MASTER (cached)"

        try:
            raw_items = self._fetch_scrip_master()
            equities, fno = parse_scrip_master(raw_items)
            if not equities:
                raise UniverseSyncError("Downloaded instrument master contains no NSE equity stocks.")
            self._write_cache(equities, fno)
            return equities, fno, "ANGEL_ONE_OPENAPI_SCRIP_MASTER"
        except Exception as exc:
            if cached:
                logger.warning("Angel One instrument master download failed (%s); using last downloaded copy.", exc)
                return cached[0], cached[1], "ANGEL_ONE_OPENAPI_SCRIP_MASTER (cached)"
            raise UniverseSyncError(
                f"Could not download the Angel One instrument master: {exc}"
            ) from exc

    def _fetch_scrip_master(self) -> List[Dict[str, Any]]:
        """Downloads the official Angel One OpenAPIScripMaster.json."""
        req = urllib.request.Request(
            ANGEL_ONE_SCRIP_MASTER_URL,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"},
        )
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as res:
            data = json.loads(res.read().decode("utf-8"))
        if not isinstance(data, list):
            raise UniverseSyncError("Unexpected instrument master format.")
        return data

    def _read_cache(self) -> Optional[Tuple[Dict[str, Dict[str, Any]], Dict[str, int], float]]:
        try:
            with open(CACHE_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            equities = data.get("equities")
            fno = data.get("fno")
            fetched_at = float(data.get("fetched_at", 0))
            if not isinstance(equities, dict) or not isinstance(fno, dict) or not equities:
                return None
            return equities, {k: int(v) for k, v in fno.items()}, max(0.0, time.time() - fetched_at)
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _write_cache(self, equities: Dict[str, Dict[str, Any]], fno: Dict[str, int]) -> None:
        try:
            tmp = CACHE_FILE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fetched_at": time.time(), "equities": equities, "fno": fno}, f)
            os.replace(tmp, CACHE_FILE_PATH)
        except OSError as exc:
            logger.warning("Could not write instrument master cache: %s", exc)
