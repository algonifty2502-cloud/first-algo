"""LIVE mode: the 3-candle strategy on the selected strike's own live rate sends REAL Angel One
placeOrder requests (here a fake SmartAPI), confirms fills from the order book, and exits
exactly the quantity held in the demat."""
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.broker.angel_one import AngelOneAdapter
from app.broker.base import BrokerType, ExecutionMode
from app.broker.registry import clear_user_broker_registry, get_user_broker_registry
from app.execution import paper_bridge
from app.execution.paper_bridge import handle_strategy_signals
from app.market_data.angel_one_feed import LiveTick
from app.strategy import user_strategy_registry as usr
from app.strategy.three_candle_engine import CandleData, ThreeCandleState
from app.strategy.user_strategy_registry import clear_user_strategy_engine, get_user_dual_strategy_engines
from tests.test_multi_user_isolation import create_test_app, setup_user

SYMBOL = "NIFTY08DEC2625950CE"
TOKEN = "54321"


class FakeSmartApi(AngelOneAdapter):
    """Angel One adapter whose HTTP layer is an in-memory broker (no network)."""

    def __init__(self) -> None:
        super().__init__(sandbox=False)
        self._connected = True
        self._live_authenticated = True
        self._jwt_token = "jwt"
        self._api_key = "key"
        self.placed: list[dict] = []
        self.orders: dict[str, dict] = {}
        self.net: dict[str, int] = {}
        self.outcomes: list[str] = []  # per order: "complete" | "rejected"
        self.fill_price = Decimal("101.50")  # MARKET orders fill here
        self.ltp: Decimal | None = None  # last traded price: LIMIT / stop-limit orders fill against it
        self.cancelled: list[tuple[str, str]] = []

    def _fill(self, row: dict, price: Decimal) -> None:
        qty = int(row["quantity"])
        row.update(filledshares=str(qty), averageprice=float(price), orderstatus="complete", text="")
        sign = 1 if row["transactiontype"] == "BUY" else -1
        self.net[row["tradingsymbol"]] = self.net.get(row["tradingsymbol"], 0) + sign * qty

    def trade(self, price) -> None:
        """The market trades at `price`: trigger stop orders and fill limit orders that it reaches."""
        self.ltp = Decimal(str(price))
        for row in self.orders.values():
            if row["orderstatus"] == "trigger pending":
                trig = Decimal(row["triggerprice"])
                if (row["transactiontype"] == "BUY" and self.ltp >= trig) or (
                        row["transactiontype"] == "SELL" and self.ltp <= trig):
                    row["orderstatus"] = "open"
            if row["orderstatus"] == "open":
                limit = Decimal(row["price"])
                if (row["transactiontype"] == "BUY" and self.ltp <= limit) or (
                        row["transactiontype"] == "SELL" and self.ltp >= limit):
                    self._fill(row, limit)

    def _smartapi_request(self, path, payload=None, method="GET", timeout=10.0):
        if path.endswith("/placeOrder"):
            self.placed.append(dict(payload))
            oid = f"ORD{len(self.placed)}"
            outcome = self.outcomes.pop(0) if self.outcomes else "complete"
            qty = int(payload["quantity"])
            row = {
                "orderid": oid,
                "uniqueorderid": f"U-{oid}",
                "tradingsymbol": payload["tradingsymbol"],
                "transactiontype": payload["transactiontype"],
                "ordertype": payload["ordertype"],
                "variety": payload["variety"],
                "ordertag": payload.get("ordertag", ""),
                "price": payload["price"],
                "triggerprice": payload["triggerprice"],
                "quantity": str(qty),
                "filledshares": "0",
                "averageprice": 0,
                "orderstatus": "rejected",
                "text": "RMS: Margin Exceeds",
            }
            self.orders[oid] = row
            if outcome == "complete":
                row["text"] = ""
                if payload["ordertype"] == "MARKET":
                    self._fill(row, self.fill_price)
                else:
                    row["orderstatus"] = "trigger pending" if payload["ordertype"].startswith("STOPLOSS") else "open"
                    if self.ltp is not None:
                        self.trade(self.ltp)
            return {"status": True, "message": "SUCCESS", "data": {"orderid": oid, "uniqueorderid": f"U-{oid}"}}
        if path.endswith("/getOrderBook"):
            return {"status": True, "data": list(self.orders.values())}
        if path.endswith("/getPosition"):
            return {"status": True, "data": [
                {"tradingsymbol": s, "exchange": "NFO", "netqty": str(q)} for s, q in self.net.items()
            ]}
        if path.endswith("/cancelOrder"):
            self.cancelled.append((payload["orderid"], payload["variety"]))
            row = self.orders.get(payload["orderid"])
            if row is not None and row["orderstatus"] in ("open", "trigger pending"):
                row["orderstatus"] = "cancelled"
            return {"status": True, "data": {}}
        return {"status": True, "data": {}}


@pytest.fixture
def live_user(monkeypatch):
    from app.execution import live_resting

    # These suites cover the LIMIT order style; test_live_market_orders.py covers MARKET, the default.
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "live_order_type", "LIMIT")
    paper_bridge._BUY_ATTEMPTS.clear()
    monkeypatch.setattr(live_resting, "AUTO_RECONCILE", False)
    live_resting.reset()
    app, factory, _engine = create_test_app(monkeypatch)
    monkeypatch.setattr(paper_bridge, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "_LIVE_EXIT_RETRY_SECONDS", 0.0)
    client = TestClient(app, base_url="http://testserver")
    user, _csrf = setup_user(client, "Live Exec", "LIVEX1", "livex1@example.com")
    uid = user["id"]

    fake = FakeSmartApi()
    reg = get_user_broker_registry(uid)
    reg._adapters[BrokerType.ANGEL_ONE] = fake
    reg._selected_broker = BrokerType.ANGEL_ONE
    reg._execution_mode = ExecutionMode.LIVE
    reg._live_trading_enabled = True

    # No price is asked from the fake broker behind a test's back; test_live_quotes checks that part.
    monkeypatch.setattr("app.execution.live_safety.watch_quotes", lambda *a, **k: None)
    # Live entries stop at square-off time : keep these tests independent of the wall clock by
    # moving it to the end of the day.
    from datetime import time as dtime

    from app.risk.schemas import RiskSettingsUpdate
    from app.risk.service import update_risk_settings

    # SYMBOL's own expiry day, so it is never "expired" whatever day the tests run.
    monkeypatch.setattr("app.risk.guard._today_ist", lambda: datetime(2026, 12, 8).date())
    with factory() as session:
        session.info["user_id"] = uid
        update_risk_settings(session, RiskSettingsUpdate(square_off_time=dtime(23, 59)))
        session.commit()

    with factory() as session:
        session.info["user_id"] = uid
        eng = get_user_dual_strategy_engines(uid, session)["CE"]
    eng.setup.user_id = uid
    eng.setup.data_feed_valid = True
    eng.instrument_id = SYMBOL
    eng.setup.instrument_id = SYMBOL
    eng.setup.selected_contract_id = SYMBOL
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings[uid] = {
            "CE": {"symbol": SYMBOL, "token": TOKEN, "lots": 2, "lot_size": 65},
        }
    try:
        yield uid, eng, fake
    finally:
        # Let order-confirmation threads of this test finish before its database goes away, so
        # they never write into the next test's database.
        import threading

        for t in threading.enumerate():
            if t.name.startswith(("live-buy-confirm", "live-sell-confirm")):
                t.join(timeout=20)
        clear_user_strategy_engine(uid, force=True)
        clear_user_broker_registry(uid)
        paper_bridge._LIVE_EXIT_LAST_ATTEMPT.clear()
        live_resting.reset()


def _tick(price: str, ts: datetime) -> LiveTick:
    px = Decimal(price)
    return LiveTick(token=TOKEN, exchange_type=2, last_traded_price=px, best_bid=px, best_ask=px,
                    volume=100, exchange_timestamp=ts)


def _wait_for(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _confirmations_done(timeout=20.0):
    """Wait for the BUY / SELL confirmation threads (fill recording, target placement) to finish."""
    import threading

    for t in threading.enumerate():
        if t.name.startswith(("live-buy-confirm", "live-sell-confirm")):
            t.join(timeout=timeout)


def _build_setup_and_breakout(uid, eng, fake=None):
    """C1 red 100-110 (H 112 / L 95); C2 green breaks 95 low, stays < 112 (H 105 / L 90); C3 > 105."""
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_candle(CandleData(open=Decimal("92"), high=Decimal("105"), low=Decimal("90"), close=Decimal("104"),
                                  timestamp=t0 + timedelta(minutes=5)))
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert eng.setup.stop_loss_level == Decimal("89.50")  # C2 low 90 - 0.50
    assert eng.setup.target_level == Decimal("117.00")  # 105 + (105-90)*0.8
    ts = t0 + timedelta(minutes=10, seconds=5)
    if fake is not None:
        fake.trade("105.00")  # the market trades at C2 high on its way through the breakout
    eng.process_tick(Decimal("105.50"), ts)
    assert eng.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2)
    return ts


def test_live_breakout_buy_then_stop_loss_sell_go_to_broker(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng, fake)

    buy = fake.placed[0]
    assert buy["transactiontype"] == "BUY"
    assert buy["tradingsymbol"] == SYMBOL and buy["symboltoken"] == TOKEN
    assert buy["quantity"] == "130"  # 2 lots x 65
    # Never above C2 high: a LIMIT BUY at exactly 105.00
    assert buy["ordertype"] == "LIMIT" and Decimal(buy["price"]) == Decimal("105")
    assert buy["producttype"] == "INTRADAY" and buy["exchange"] == "NFO"

    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    assert eng.setup.has_active_position
    assert eng.setup.entry_quantity == 130
    assert eng.setup.option_entry_avg_price == Decimal("105")  # exact C2 high
    # Target LIMIT SELL rests at 117.00 right after the fill
    assert _wait_for(lambda: len(fake.placed) == 2)
    tgt = fake.placed[1]
    assert tgt["transactiontype"] == "SELL" and tgt["ordertype"] == "LIMIT" and Decimal(tgt["price"]) == Decimal("117")

    # Stop loss (SL-M): live strike rate falls strictly below the SL (89.50 = C2 low 90 - 0.50)
    fake.fill_price = Decimal("89.45")
    fake.trade("89.45")
    eng.process_tick(Decimal("89.45"), ts + timedelta(seconds=30))
    assert eng.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED
    handle_strategy_signals(eng, _tick("89.45", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)

    # The resting target is cancelled first, then one MARKET SELL of the held quantity.
    assert ("ORD2", "NORMAL") in fake.cancelled
    sell = fake.placed[2]
    assert sell["transactiontype"] == "SELL" and sell["ordertype"] == "MARKET"
    assert sell["quantity"] == "130" and sell["symboltoken"] == TOKEN
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert not eng.setup.has_active_position
    assert fake.net[SYMBOL] == 0


def test_live_target_exit(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    assert _wait_for(lambda: len(fake.placed) == 2)  # resting target LIMIT SELL
    fake.trade("117.40")  # market reaches the target: the resting limit fills at exactly 117.00
    eng.process_tick(Decimal("117.40"), ts + timedelta(seconds=40))
    assert eng.setup.state == ThreeCandleState.TARGET_TRIGGERED
    handle_strategy_signals(eng, _tick("117.40", ts + timedelta(seconds=40)), user_id=uid, side="CE", lots=2)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert len(fake.placed) == 2  # no extra market SELL
    target_row = fake.orders["ORD2"]
    assert target_row["orderstatus"] == "complete" and Decimal(str(target_row["averageprice"])) == Decimal("117")
    assert fake.net[SYMBOL] == 0


def test_rejected_live_buy_never_opens_a_position(live_user):
    uid, eng, fake = live_user
    fake.outcomes = ["rejected"]
    _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.INVALIDATED)
    assert not eng.setup.has_active_position
    assert "Margin" in (eng.setup.status_message or "")
    assert fake.net.get(SYMBOL, 0) == 0


def test_exit_sells_only_what_the_demat_holds_and_never_goes_short(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    _confirmations_done()  # target LIMIT SELL is resting before the exit tick

    fake.net[SYMBOL] = 65  # user manually sold one lot from the broker app
    eng.process_tick(Decimal("89"), ts + timedelta(seconds=30))
    handle_strategy_signals(eng, _tick("89", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
    assert fake.placed[-1]["quantity"] == "65"
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert fake.net[SYMBOL] == 0


def test_exit_when_demat_already_flat_places_no_order(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    _confirmations_done()  # target LIMIT SELL is resting before the exit tick

    fake.net[SYMBOL] = 0  # squared off manually: Angel One's order book lists that SELL
    fake.orders["MANUAL1"] = {
        "orderid": "MANUAL1", "tradingsymbol": SYMBOL, "transactiontype": "SELL", "ordertype": "MARKET",
        "variety": "NORMAL", "ordertag": "", "price": "0", "triggerprice": "0", "quantity": "130",
        "filledshares": "130", "averageprice": 100.0, "orderstatus": "complete", "text": "",
    }
    eng.process_tick(Decimal("89"), ts + timedelta(seconds=30))
    handle_strategy_signals(eng, _tick("89", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
    assert [p for p in fake.placed if p["ordertype"] == "MARKET"] == []  # no SELL sent
    assert eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_rejected_stop_loss_sell_is_retried_until_filled(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    _confirmations_done()  # target LIMIT SELL is resting before the exit tick

    fake.outcomes = ["rejected", "complete"]
    eng.process_tick(Decimal("89"), ts + timedelta(seconds=30))
    handle_strategy_signals(eng, _tick("89", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
    # First SELL rejected -> position stays protected, back to SL-triggered state
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED)
    assert eng.setup.has_active_position

    handle_strategy_signals(eng, _tick("88.5", ts + timedelta(seconds=32)), user_id=uid, side="CE", lots=2)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    sells = [p for p in fake.placed if p["transactiontype"] == "SELL" and p["ordertype"] == "MARKET"]
    assert len(sells) == 2 and fake.net[SYMBOL] == 0


def test_c2_breaking_c1_high_never_places_an_order(live_user):
    uid, eng, fake = live_user
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_tick(Decimal("112.05"), t0 + timedelta(minutes=5, seconds=10))
    assert eng.setup.state == ThreeCandleState.INVALIDATED
    handle_strategy_signals(eng, _tick("112.05", t0 + timedelta(minutes=5, seconds=10)), user_id=uid, side="CE", lots=2)
    assert fake.placed == []


# --- Angel One error replies must never look like "flat demat" or a placed order ---------------
_GATEWAY_INVALID_TOKEN = {"success": False, "message": "Invalid Token", "errorCode": "AG8001", "data": ""}


def _adapter_replying(reply):
    a = AngelOneAdapter(sandbox=False)
    a._smartapi_request = lambda *args, **kwargs: reply
    return a


def test_net_quantity_unknown_when_session_invalid():
    assert _adapter_replying(_GATEWAY_INVALID_TOKEN).fetch_net_quantity("NIFTY15DEC2625600CE") is None


def test_net_quantity_zero_when_demat_genuinely_flat():
    assert _adapter_replying({"status": True, "message": "SUCCESS", "errorcode": "", "data": None}).fetch_net_quantity("NIFTY15DEC2625600CE") == 0


def test_order_status_unknown_when_session_invalid():
    assert _adapter_replying(_GATEWAY_INVALID_TOKEN).fetch_live_order_status("123") is None


def test_place_order_raises_with_gateway_error_code():
    from app.broker.base import BrokerOrderRequest, OrderSide, OrderType

    a = _adapter_replying(_GATEWAY_INVALID_TOKEN)
    req = BrokerOrderRequest(trading_symbol="NIFTY15DEC2625600CE", symbol_token="52788", exchange="NFO",
                             side=OrderSide.BUY, quantity=65, order_type=OrderType.MARKET)
    with pytest.raises(RuntimeError, match="AG8001"):
        a._place_real_order(req)


# --- placeOrder network failures: retry only when Angel One never got the order ---------------
import ssl as _ssl
import urllib.error as _urlerr


def _buy_req():
    from app.broker.base import BrokerOrderRequest, OrderSide, OrderType

    return BrokerOrderRequest(trading_symbol="NIFTY15DEC2625900CE", symbol_token="52790", exchange="NFO",
                              side=OrderSide.BUY, quantity=65, order_type=OrderType.MARKET,
                              client_order_id="ALGOCEabcd1234")


def _fast(a, monkeypatch):
    monkeypatch.setattr(a, "_PLACE_RETRY_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(a, "_PLACE_LOOKUP_DELAY_SECONDS", 0, raising=False)
    return a


def test_place_order_retries_after_tls_handshake_timeout(monkeypatch):
    a = _fast(AngelOneAdapter(sandbox=False), monkeypatch)
    calls = []

    def fake(path, payload=None, method="GET", timeout=10.0):
        calls.append(path)
        if len(calls) == 1:
            raise _urlerr.URLError(TimeoutError("_ssl.c:993: The handshake operation timed out"))
        return {"status": True, "message": "SUCCESS", "data": {"orderid": "OID1"}}

    a._smartapi_request = fake
    resp = a._place_real_order(_buy_req())
    assert resp.order_id == "OID1" and len(calls) == 2


def test_place_order_gives_up_cleanly_when_unreachable(monkeypatch):
    a = _fast(AngelOneAdapter(sandbox=False), monkeypatch)
    sent = []

    def fake(path, payload=None, method="GET", timeout=10.0):
        sent.append(path)
        raise _urlerr.URLError(_ssl.SSLError("handshake timed out"))

    a._smartapi_request = fake
    with pytest.raises(RuntimeError, match="NOT placed"):
        a._place_real_order(_buy_req())
    assert len(sent) == 3


def test_place_order_lost_reply_is_recovered_from_order_book_not_resent(monkeypatch):
    a = _fast(AngelOneAdapter(sandbox=False), monkeypatch)
    placed = []
    now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d-%b-%Y %H:%M:%S")

    def fake(path, payload=None, method="GET", timeout=10.0):
        if path.endswith("placeOrder"):
            placed.append(payload)
            raise TimeoutError("The read operation timed out")
        return {"status": True, "data": [{"orderid": "OID9", "ordertag": "ALGOCEabcd1234",
                                           "tradingsymbol": "NIFTY15DEC2625900CE", "transactiontype": "BUY",
                                           "updatetime": now_ist}]}

    a._smartapi_request = fake
    resp = a._place_real_order(_buy_req())
    assert resp.order_id == "OID9" and len(placed) == 1


def test_place_order_lost_reply_without_book_entry_is_not_resent(monkeypatch):
    a = _fast(AngelOneAdapter(sandbox=False), monkeypatch)
    placed = []

    def fake(path, payload=None, method="GET", timeout=10.0):
        if path.endswith("placeOrder"):
            placed.append(payload)
            raise TimeoutError("The read operation timed out")
        return {"status": True, "data": None}

    a._smartapi_request = fake
    with pytest.raises(RuntimeError, match="NOT placed"):
        a._place_real_order(_buy_req())
    assert len(placed) == 1


def test_feed_signal_runs_off_the_feed_thread(live_user, monkeypatch):
    """background=True returns at once; the BUY still goes to the broker from a worker thread."""
    import threading

    uid, eng, fake = live_user
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_candle(CandleData(open=Decimal("92"), high=Decimal("105"), low=Decimal("90"), close=Decimal("104"),
                                  timestamp=t0 + timedelta(minutes=5)))
    ts = t0 + timedelta(minutes=10, seconds=5)
    eng.process_tick(Decimal("105.50"), ts)

    gate = threading.Event()
    placing_thread: list[str] = []
    original = fake._smartapi_request

    def slow_request(path, payload=None, method="GET", timeout=10.0):
        if "placeOrder" in path:
            placing_thread.append(threading.current_thread().name)
            gate.wait(5)
        return original(path, payload, method, timeout)

    monkeypatch.setattr(fake, "_smartapi_request", slow_request)
    monkeypatch.setattr(paper_bridge, "_background_supported", lambda: True)
    fake.trade("105.00")
    started = time.monotonic()
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2, background=True)
    assert time.monotonic() - started < 0.5  # the feed thread is not held while the order is placed
    # A second tick while the BUY is in flight never sends a duplicate order.
    handle_strategy_signals(eng, _tick("105.60", ts), user_id=uid, side="CE", lots=2, background=True)
    gate.set()
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    assert len([p for p in fake.placed if p["transactiontype"] == "BUY"]) == 1
    assert placing_thread and placing_thread[0].startswith("signal-exec")
