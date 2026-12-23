"""NSE trading days (equity and equity-derivatives segments).

Weekday holidays as announced by NSE: 2026 from the exchange's holiday page, 2027 from circular
NSE/FAOP/78112 of 22 December 2026. NSE publishes the next year's list every December: add it here.
A year without a list is treated as having no weekday holidays, and a warning is logged.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

HOLIDAYS: dict[int, dict[date, str]] = {
    2026: {
        date(2026, 1, 15): "Municipal Corporation Election - Maharashtra",
        date(2026, 1, 26): "Republic Day",
        date(2026, 3, 3): "Holi",
        date(2026, 3, 26): "Shri Ram Navami",
        date(2026, 3, 31): "Shri Mahavir Jayanti",
        date(2026, 4, 3): "Good Friday",
        date(2026, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
        date(2026, 5, 1): "Maharashtra Day",
        date(2026, 5, 28): "Bakri Id",
        date(2026, 6, 26): "Muharram",
        date(2026, 9, 14): "Ganesh Chaturthi",
        date(2026, 10, 2): "Mahatma Gandhi Jayanti",
        date(2026, 10, 20): "Dussehra",
        date(2026, 11, 10): "Diwali-Balipratipada",
        date(2026, 11, 24): "Prakash Gurpurb Sri Guru Nanak Dev",
        date(2026, 12, 25): "Christmas",
    },
    2027: {
        date(2027, 1, 26): "Republic Day",
        date(2027, 3, 10): "Id-Ul-Fitr",
        date(2027, 3, 22): "Holi",
        date(2027, 3, 26): "Good Friday",
        date(2027, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
        date(2027, 4, 15): "Shri Ram Navami",
        date(2027, 4, 19): "Shri Mahavir Jayanti",
        date(2027, 5, 17): "Bakri Id",
        date(2027, 6, 16): "Muharram",
        date(2027, 10, 29): "Diwali Laxmi Pujan",
    },
}
_warned: set[int] = set()


def closed_reason(day: date) -> Optional[str]:
    """Why NSE is closed on this day, or None on a trading day."""
    if day.weekday() >= 5:
        return "Saturday" if day.weekday() == 5 else "Sunday"
    year = HOLIDAYS.get(day.year)
    if year is None:
        if day.year not in _warned:
            _warned.add(day.year)
            logger.warning("NSE holiday list for %s is missing in market_calendar.py", day.year)
        return None
    return year.get(day)


def is_trading_day(day: date) -> bool:
    return closed_reason(day) is None
