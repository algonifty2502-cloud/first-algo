"""A bound strike that sends no live ticks gets its feed subscription sent again."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from app.market_data import tick_watchdog
from tests.test_algo_sides import CE_TOK, PE_TOK, dual_user  # noqa: F401

MARKET_NOW = datetime(2026, 12, 21, 4, 30, tzinfo=timezone.utc)  # Monday 10:00 IST


@pytest.fixture()
def feed(monkeypatch, dual_user):
    from app.market_data.angel_one_feed import angel_one_feed

    tick_watchdog.reset()
    sent: list[str] = []
    monkeypatch.setattr(angel_one_feed, "connected", True, raising=False)
    monkeypatch.setattr(angel_one_feed, "last_tick_at_by_token", {})
    monkeypatch.setattr(angel_one_feed, "resubscribe", lambda tok, **kw: sent.append(tok) or True)
    yield dual_user, angel_one_feed, sent
    tick_watchdog.reset()


def _silent_since(token: str, seconds: float) -> None:
    tick_watchdog._first_seen[token] = time.monotonic() - seconds


def test_silent_bound_strike_is_resubscribed_once_per_gap(feed):
    (user_id, factory), angel_one_feed, sent = feed
    assert tick_watchdog.check(MARKET_NOW, force=True) == []  # just bound: not silent yet
    _silent_since(CE_TOK, 45)
    angel_one_feed.last_tick_at_by_token[PE_TOK] = MARKET_NOW - timedelta(seconds=3)  # PE is ticking
    assert tick_watchdog.check(MARKET_NOW, force=True) == [CE_TOK]
    assert sent == [CE_TOK]
    assert tick_watchdog.check(MARKET_NOW, force=True) == []  # not again within the gap


def test_token_that_stopped_ticking_is_resubscribed(feed):
    (user_id, factory), angel_one_feed, sent = feed
    angel_one_feed.last_tick_at_by_token[CE_TOK] = MARKET_NOW - timedelta(seconds=40)
    angel_one_feed.last_tick_at_by_token[PE_TOK] = MARKET_NOW - timedelta(seconds=2)
    assert tick_watchdog.check(MARKET_NOW, force=True) == [CE_TOK]


def test_outside_market_hours_nothing_is_resubscribed(feed):
    (user_id, factory), angel_one_feed, sent = feed
    _silent_since(CE_TOK, 600)
    after_close = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)  # 16:00 IST
    assert tick_watchdog.check(after_close, force=True) == []
    assert sent == []


def test_paused_algo_leg_is_not_watched(feed):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    (user_id, factory), angel_one_feed, sent = feed
    for eng in get_user_dual_strategy_engines(user_id).values():
        eng.setup.data_feed_valid = False
    _silent_since(CE_TOK, 600)
    _silent_since(PE_TOK, 600)
    assert tick_watchdog.check(MARKET_NOW, force=True) == []


def test_warning_is_written_to_system_logs(feed):
    from sqlalchemy import select

    from app.audit.models import SystemLogRecord

    (user_id, factory), angel_one_feed, sent = feed
    angel_one_feed.last_tick_at_by_token[PE_TOK] = MARKET_NOW
    _silent_since(CE_TOK, 120)
    tick_watchdog.check(MARKET_NOW, force=True)
    end = time.monotonic() + 3
    ev = None
    while time.monotonic() < end and ev is None:
        with factory() as s:
            s.info["user_id"] = user_id
            ev = s.scalar(select(SystemLogRecord).where(SystemLogRecord.event == "feed_token_resubscribed"))
        time.sleep(0.05)
    assert ev is not None and ev.severity == "WARNING"


def test_token_added_while_connected_is_sent_on_the_open_connection():
    """Root cause of 21 Dec: a subscribe() while the feed was connected was only queued for the
    next reconnect. It must go out on the live WebSocket immediately."""
    import asyncio
    import json

    from app.market_data.angel_one_feed import AngelOneFeed

    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send(self, msg):
            self.sent.append(json.loads(msg))

    feed = AngelOneFeed()
    ws = FakeWS()
    feed._ws = ws
    asyncio.run(feed._send_subscribe([{"exchangeType": 2, "tokens": ["44444"], "mode": 1}]))
    assert ws.sent and ws.sent[0]["params"]["tokenList"] == [{"exchangeType": 2, "tokens": ["44444"]}]

    feed._ws = None  # not connected: nothing to send now (goes out with the full list on connect)
    asyncio.run(feed._send_subscribe([{"exchangeType": 2, "tokens": ["55555"], "mode": 1}]))
    assert len(ws.sent) == 1
