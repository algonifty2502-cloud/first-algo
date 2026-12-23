"""Keep the NIFTY option contract list current.

The bundled nfo_nifty_instruments.json is a snapshot; new weekly expiries appear at the exchange every
week. This job reads Angel One's public instrument list once per day before the market opens (and at
start), keeps only the NIFTY options, and hands them to the live option service. The full list is
large, so it is parsed while it streams in and never held in memory. If it cannot be read, the
current list stays in use and the job tries again.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.request
from datetime import date, datetime, time as dtime
from typing import Any, Iterable, Iterator, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
IST = ZoneInfo("Asia/Kolkata")
REFRESH_AT = dtime(8, 30)          # Angel One publishes the day's list in the early morning
RETRY_SECONDS = 300.0
CHECK_SECONDS = 60.0
MIN_CONTRACTS = 300                # fewer than this is a broken download
_OBJECT = re.compile(r"\{[^{}]*\}")


def iter_objects(chunks: Iterable[bytes]) -> Iterator[str]:
    """The flat JSON objects of the list, one by one, from a stream of byte chunks."""
    import codecs

    decode = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
    buffer = ""
    for chunk in chunks:
        buffer += decode(chunk)
        end = 0
        for m in _OBJECT.finditer(buffer):
            end = m.end()
            yield m.group(0)
        buffer = buffer[end:]


def nifty_option(raw: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The app's contract row for a NIFTY index option of the NFO segment, else None."""
    if raw.get("name") != "NIFTY" or raw.get("exch_seg") != "NFO" or raw.get("instrumenttype") != "OPTIDX":
        return None
    symbol = str(raw.get("symbol") or "")
    kind = symbol[-2:]
    if kind not in ("CE", "PE") or not raw.get("token"):
        return None
    try:
        expiry = datetime.strptime(str(raw.get("expiry") or ""), "%d%b%Y").strftime("%Y-%m-%d")
        strike = float(raw.get("strike") or 0) / 100.0
        tick = float(raw.get("tick_size") or 5)
        lot = int(float(raw.get("lotsize") or 65))
    except ValueError:
        return None
    return {
        "token": str(raw["token"]), "symbol": symbol, "trading_symbol": symbol, "name": "NIFTY",
        "expiry_raw": raw.get("expiry"), "expiry_date": expiry, "strike": strike, "lotsize": lot,
        "instrumenttype": "OPTIDX", "exch_seg": "NFO",
        "tick_size": tick / 100.0 if tick > 1 else tick, "option_type": kind,
    }


def _download(timeout: float = 60.0) -> Iterator[bytes]:
    req = urllib.request.Request(URL, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        while chunk := resp.read(1 << 18):
            yield chunk


def fetch_contracts(chunks: Optional[Iterable[bytes]] = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for text in iter_objects(_download() if chunks is None else chunks):
        if '"NIFTY"' not in text or '"NFO"' not in text:
            continue
        try:
            row = nifty_option(json.loads(text))
        except ValueError:
            continue
        if row is not None:
            out.append(row)
    return out


def refresh_once(chunks: Optional[Iterable[bytes]] = None) -> bool:
    """Load today's list into the live option service. False (list unchanged) when it is not usable."""
    from app.options.live_market_service import live_option_service

    today = datetime.now(IST).date().isoformat()
    rows = [r for r in fetch_contracts(chunks) if r["expiry_date"] >= today]
    if len(rows) < MIN_CONTRACTS:
        logger.error("Contract list not refreshed: only %d NIFTY options received", len(rows))
        return False
    live_option_service.replace_instruments(rows)
    logger.info("Contract list refreshed: %d NIFTY options, nearest expiry %s", len(rows),
                live_option_service.nearest_expiry())
    return True


class InstrumentRefresher:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._done_for: Optional[date] = None

    def due(self, now: datetime) -> bool:
        """At start, and once more every day after REFRESH_AT."""
        return self._done_for is None or (now.date() > self._done_for and now.time() >= REFRESH_AT)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="instrument-refresh", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            wait = CHECK_SECONDS
            now = datetime.now(IST)
            if self.due(now):
                try:
                    ok = refresh_once()
                except Exception as exc:
                    logger.warning("Contract list download failed: %s", exc)
                    ok = False
                if ok:
                    # Read before REFRESH_AT: yesterday's list, so the morning refresh is still due.
                    from datetime import timedelta

                    self._done_for = now.date() if now.time() >= REFRESH_AT else now.date() - timedelta(days=1)
                else:
                    wait = RETRY_SECONDS
            self._stop.wait(wait)


instrument_refresher = InstrumentRefresher()
