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
        self.fill_price = Decimal("101.50")

    def _smartapi_request(self, path, payload=None, method="GET"):
        if path.endswith("/placeOrder"):
            self.placed.append(dict(payload))
            oid = f"ORD{len(self.placed)}"
            outcome = self.outcomes.pop(0) if self.outcomes else "complete"
            qty = int(payload["quantity"])
            filled = qty if outcome == "complete" else 0
            self.orders[oid] = {
                "orderid": oid,
                "uniqueorderid": f"U-{oid}",
                "tradingsymbol": payload["tradingsymbol"],
                "transactiontype": payload["transactiontype"],
                "quantity": str(qty),
                "filledshares": str(filled),
                "averageprice": float(self.fill_price) if filled else 0,
                "orderstatus": outcome,
                "text": "" if filled else "RMS: Margin Exceeds",
            }
            if filled:
                sign = 1 if payload["transactiontype"] == "BUY" else -1
                sym = payload["tradingsymbol"]
                self.net[sym] = self.net.get(sym, 0) + sign * filled
            return {"status": True, "message": "SUCCESS", "data": {"orderid": oid, "uniqueorderid": f"U-{oid}"}}
        if path.endswith("/getOrderBook"):
            return {"status": True, "data": list(self.orders.values())}
        if path.endswith("/getPosition"):
            return {"status": True, "data": [
                {"tradingsymbol": s, "exchange": "NFO", "netqty": str(q)} for s, q in self.net.items()
            ]}
        if path.endswith("/cancelOrder"):
            return {"status": True, "data": {}}
        return {"status": True, "data": {}}


@pytest.fixture
def live_user(monkeypatch):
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
        clear_user_strategy_engine(uid)
        clear_user_broker_registry(uid)
        paper_bridge._LIVE_EXIT_LAST_ATTEMPT.clear()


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


def _build_setup_and_breakout(uid, eng):
    """C1 red 100-110 (H 112 / L 95); C2 green breaks 95 low, stays < 112 (H 105 / L 90); C3 > 105."""
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_candle(CandleData(open=Decimal("92"), high=Decimal("105"), low=Decimal("90"), close=Decimal("104"),
                                  timestamp=t0 + timedelta(minutes=5)))
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert eng.setup.stop_loss_level == Decimal("90")
    assert eng.setup.target_level == Decimal("117.00")  # 105 + (105-90)*0.8
    ts = t0 + timedelta(minutes=10, seconds=5)
    eng.process_tick(Decimal("105.50"), ts)
    assert eng.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2)
    return ts


def test_live_breakout_buy_then_stop_loss_sell_go_to_broker(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng)

    assert len(fake.placed) == 1
    buy = fake.placed[0]
    assert buy["transactiontype"] == "BUY"
    assert buy["tradingsymbol"] == SYMBOL and buy["symboltoken"] == TOKEN
    assert buy["quantity"] == "130"  # 2 lots x 65
    assert buy["ordertype"] == "MARKET" and buy["producttype"] == "INTRADAY" and buy["exchange"] == "NFO"

    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    assert eng.setup.has_active_position
    assert eng.setup.entry_quantity == 130
    assert eng.setup.option_entry_avg_price == Decimal("101.50")  # real broker fill price

    # Stop loss: live strike rate falls strictly below C2 low (90)
    eng.process_tick(Decimal("89.95"), ts + timedelta(seconds=30))
    assert eng.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED
    handle_strategy_signals(eng, _tick("89.95", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)

    assert len(fake.placed) == 2
    sell = fake.placed[1]
    assert sell["transactiontype"] == "SELL" and sell["quantity"] == "130" and sell["symboltoken"] == TOKEN
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert not eng.setup.has_active_position
    assert fake.net[SYMBOL] == 0


def test_live_target_exit(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    eng.process_tick(Decimal("117.00"), ts + timedelta(seconds=40))
    assert eng.setup.state == ThreeCandleState.TARGET_TRIGGERED
    handle_strategy_signals(eng, _tick("117.00", ts + timedelta(seconds=40)), user_id=uid, side="CE", lots=2)
    assert fake.placed[-1]["transactiontype"] == "SELL"
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert fake.net[SYMBOL] == 0


def test_rejected_live_buy_never_opens_a_position(live_user):
    uid, eng, fake = live_user
    fake.outcomes = ["rejected"]
    _build_setup_and_breakout(uid, eng)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.INVALIDATED)
    assert not eng.setup.has_active_position
    assert "Margin" in (eng.setup.status_message or "")
    assert fake.net.get(SYMBOL, 0) == 0


def test_exit_sells_only_what_the_demat_holds_and_never_goes_short(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)

    fake.net[SYMBOL] = 65  # user manually sold one lot from the broker app
    eng.process_tick(Decimal("89"), ts + timedelta(seconds=30))
    handle_strategy_signals(eng, _tick("89", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
    assert fake.placed[-1]["quantity"] == "65"
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert fake.net[SYMBOL] == 0


def test_exit_when_demat_already_flat_places_no_order(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)

    fake.net[SYMBOL] = 0  # squared off manually
    eng.process_tick(Decimal("89"), ts + timedelta(seconds=30))
    handle_strategy_signals(eng, _tick("89", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
    assert len(fake.placed) == 1  # only the BUY
    assert eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_rejected_stop_loss_sell_is_retried_until_filled(live_user):
    uid, eng, fake = live_user
    ts = _build_setup_and_breakout(uid, eng)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)

    fake.outcomes = ["rejected", "complete"]
    eng.process_tick(Decimal("89"), ts + timedelta(seconds=30))
    handle_strategy_signals(eng, _tick("89", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
    # First SELL rejected -> position stays protected, back to SL-triggered state
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED)
    assert eng.setup.has_active_position

    handle_strategy_signals(eng, _tick("88.5", ts + timedelta(seconds=32)), user_id=uid, side="CE", lots=2)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    sells = [p for p in fake.placed if p["transactiontype"] == "SELL"]
    assert len(sells) == 2 and fake.net[SYMBOL] == 0


def test_c2_breaking_c1_high_never_places_an_order(live_user):
    uid, eng, fake = live_user
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_tick(Decimal("112.05"), t0 + timedelta(minutes=5, seconds=10))
    assert eng.setup.state == ThreeCandleState.INVALIDATED
    handle_strategy_signals(eng, _tick("112.05", t0 + timedelta(minutes=5, seconds=10)), user_id=uid, side="CE", lots=2)
    assert fake.placed == []
