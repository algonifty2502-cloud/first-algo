from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class BrokerType(str, Enum):
    ANGEL_ONE = "ANGEL_ONE"
    ZERODHA = "ZERODHA"
    MOTILAL_OSWAL = "MOTILAL_OSWAL"


class ExecutionMode(str, Enum):
    PAPER = "PAPER"
    LIVE = "LIVE"


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"
    SL_M = "SL_M"


class OrderProduct(str, Enum):
    MIS = "MIS"      # Intraday
    NRML = "NRML"    # Carry forward (Options)
    CNC = "CNC"      # Delivery


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class BrokerProfile(BaseModel):
    broker: BrokerType
    client_id: str
    client_name: str
    email: Optional[str] = None
    mobile: Optional[str] = None
    broker_specific: dict[str, Any] = Field(default_factory=dict)


class BrokerFunds(BaseModel):
    broker: BrokerType
    available_cash: Decimal = Decimal("0.00")
    collateral_margin: Decimal = Decimal("0.00")
    used_margin: Decimal = Decimal("0.00")
    total_margin: Decimal = Decimal("0.00")
    currency: str = "INR"


class BrokerPosition(BaseModel):
    broker: BrokerType
    trading_symbol: str
    exchange: str
    product_type: str
    quantity: int
    buy_quantity: int
    sell_quantity: int
    average_price: Decimal
    latest_market_price: Optional[Decimal] = None
    unrealized_pnl: Optional[Decimal] = None
    realized_pnl: Optional[Decimal] = None


class BrokerOrderRequest(BaseModel):
    trading_symbol: str
    symbol_token: Optional[str] = None  # exchange instrument token (required by Angel One placeOrder)
    exchange: str = "NFO"
    side: OrderSide
    order_type: OrderType = OrderType.MARKET
    product_type: OrderProduct = OrderProduct.NRML
    quantity: int
    price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None
    client_order_id: Optional[str] = None
    strategy_tag: str = "LL_LH_NIFTY_BUY_CE"


class BrokerOrderModifyRequest(BaseModel):
    order_id: str
    quantity: Optional[int] = None
    price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None
    order_type: Optional[OrderType] = None


class BrokerOrderResponse(BaseModel):
    broker: BrokerType
    order_id: str
    client_order_id: Optional[str] = None
    trading_symbol: str
    side: OrderSide
    order_status: OrderStatus
    requested_quantity: int
    filled_quantity: int = 0
    average_fill_price: Optional[Decimal] = None
    status_message: Optional[str] = None
    broker_timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    is_live: bool = False
    # The broker will not change this order any more (complete / rejected / cancelled).
    is_final: bool = False


class OrderOutcomeUnknown(RuntimeError):
    """The order was sent but the broker's answer was lost and could not be looked up: it may exist."""


class BrokerTrade(BaseModel):
    broker: BrokerType
    trade_id: str
    order_id: str
    trading_symbol: str
    side: OrderSide
    quantity: int
    price: Decimal
    trade_timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BrokerInstrument(BaseModel):
    broker: BrokerType
    instrument_token: str
    trading_symbol: str
    name: str
    expiry: Optional[str] = None
    strike: Optional[Decimal] = None
    lot_size: int = 1
    instrument_type: str = "OPTIDX"
    segment: str = "NFO"


class BrokerAuthResult(BaseModel):
    broker: BrokerType
    success: bool
    account_id_masked: Optional[str] = None
    message: str
    token_expiry: Optional[datetime] = None
    error: Optional[str] = None


class BrokerConnectionStatus(BaseModel):
    broker: BrokerType
    display_name: str
    connected: bool
    account_id_masked: Optional[str] = None
    token_expiry: Optional[str] = None
    execution_mode: str = "PAPER"
    live_trading_enabled: bool = False
    is_selected_for_execution: bool = False
    available_funds: Optional[str] = None
    used_margin: Optional[str] = None
    positions_count: int = 0
    orders_count: int = 0
    blockers: list[str] = Field(default_factory=list)
    message: str = "NOT CONNECTED"
    # Outbound proxy (host:port) this broker's requests use, when the user set one.
    outbound_proxy: Optional[str] = None


class BrokerAdapter(ABC):
    """Common interface implemented by each broker adapter."""

    @property
    @abstractmethod
    def broker_type(self) -> BrokerType: ...

    @property
    @abstractmethod
    def display_name(self) -> str: ...

    def is_connected(self) -> bool:
        """Returns True if broker session is actively authenticated."""
        return getattr(self, "_connected", False)

    @abstractmethod
    def authenticate(self, credentials: dict[str, Any]) -> BrokerAuthResult:
        """Authenticate with broker API using official auth protocol."""
        ...

    @abstractmethod
    def disconnect(self) -> bool:
        """Invalidate tokens and disconnect broker session."""
        ...

    @abstractmethod
    def test_connection(self) -> dict[str, Any]:
        """Verify API handshake and credentials validity."""
        ...

    @abstractmethod
    def get_profile(self) -> BrokerProfile:
        """Retrieve authenticated user's broker profile."""
        ...

    @abstractmethod
    def get_funds(self) -> BrokerFunds:
        """Fetch cash and margin balances from broker."""
        ...

    @abstractmethod
    def get_positions(self) -> list[BrokerPosition]:
        """Fetch open and closed positions for the trading session."""
        ...

    @abstractmethod
    def get_orders(self) -> list[BrokerOrderResponse]:
        """Fetch today's order book from broker."""
        ...

    @abstractmethod
    def get_instruments(self) -> list[BrokerInstrument]:
        """Fetch instrument master/contracts list."""
        ...

    @abstractmethod
    def place_order(self, order: BrokerOrderRequest, is_live: bool = False) -> BrokerOrderResponse:
        """Place BUY or SELL order. If is_live is False, routes safely in paper simulation."""
        ...

    @abstractmethod
    def modify_order(self, order_id: str, updates: BrokerOrderModifyRequest) -> BrokerOrderResponse:
        """Modify open pending order at broker."""
        ...

    @abstractmethod
    def cancel_order(self, order_id: str) -> BrokerOrderResponse:
        """Cancel open pending order at broker."""
        ...

    @abstractmethod
    def get_order_status(self, order_id: str) -> BrokerOrderResponse:
        """Poll latest status of a placed order."""
        ...

    @abstractmethod
    def get_trade_book(self) -> list[BrokerTrade]:
        """Fetch executed trade details from broker."""
        ...

    @abstractmethod
    def get_status(self, is_selected: bool = False) -> BrokerConnectionStatus:
        """Get summarized connection status for dashboard."""
        ...
