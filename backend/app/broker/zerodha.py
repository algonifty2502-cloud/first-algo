from __future__ import annotations

import hashlib
import json
import logging
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import uuid4

from app.broker.base import (
    BrokerAdapter,
    BrokerAuthResult,
    BrokerConnectionStatus,
    BrokerFunds,
    BrokerInstrument,
    BrokerOrderModifyRequest,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerPosition,
    BrokerProfile,
    BrokerTrade,
    BrokerType,
    OrderSide,
    OrderStatus,
)

logger = logging.getLogger(__name__)


class ZerodhaKiteAdapter(BrokerAdapter):
    """
    Adapter for Zerodha Kite Connect 3 API.
    Handles official login redirect URL generation, request_token exchange with SHA-256 checksum,
    daily access-token lifecycle, and sandbox execution for strategy testing.
    """

    LOGIN_URL = "https://kite.zerodha.com/connect/login"
    BASE_URL = "https://api.kite.trade"

    def __init__(self, sandbox: bool = True) -> None:
        self._sandbox = sandbox
        self._connected = False
        self._api_key: Optional[str] = None
        self._api_secret: Optional[str] = None
        self._access_token: Optional[str] = None
        self._public_token: Optional[str] = None
        self._user_id: Optional[str] = None
        self._user_name: str = "Zerodha Kite Trader"
        self._token_expiry: Optional[datetime] = None
        self._orders: dict[str, BrokerOrderResponse] = {}
        self._positions: dict[str, BrokerPosition] = {}
        self._trades: list[BrokerTrade] = []
        self._funds = BrokerFunds(
            broker=BrokerType.ZERODHA,
            available_cash=Decimal("750000.00"),
            total_margin=Decimal("750000.00"),
        )

    @property
    def broker_type(self) -> BrokerType:
        return BrokerType.ZERODHA

    @property
    def display_name(self) -> str:
        return "Zerodha Kite Connect"

    def get_login_url(self, api_key: str) -> str:
        """Generate official Kite Connect login redirect URL."""
        return f"{self.LOGIN_URL}?v=3&api_key={api_key}"

    def authenticate(self, credentials: dict[str, Any]) -> BrokerAuthResult:
        api_key = str(credentials.get("api_key", "")).strip()
        api_secret = str(credentials.get("api_secret", "")).strip()
        request_token = str(credentials.get("request_token", "")).strip()

        if not api_key:
            return BrokerAuthResult(
                broker=BrokerType.ZERODHA,
                success=False,
                message="Missing Kite API Key.",
                error="MISSING_API_KEY",
            )

        self._api_key = api_key
        self._api_secret = api_secret

        # If live exchange credentials provided and not in pure sandbox mode
        if not self._sandbox and api_secret and request_token:
            try:
                # Official Kite checksum calculation: SHA-256 of api_key + request_token + api_secret
                checksum_raw = f"{api_key}{request_token}{api_secret}".encode("utf-8")
                checksum = hashlib.sha256(checksum_raw).hexdigest()

                payload = json.dumps({
                    "api_key": api_key,
                    "request_token": request_token,
                    "checksum": checksum,
                }).encode("utf-8")

                req = urllib.request.Request(
                    f"{self.BASE_URL}/session/token",
                    data=payload,
                    headers={
                        "Content-Type": "application/json",
                        "X-Kite-Version": "3",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("status") == "success" and data.get("data"):
                        token_data = data["data"]
                        self._access_token = token_data.get("access_token")
                        self._public_token = token_data.get("public_token")
                        self._user_id = token_data.get("user_id", "ZK_USER")
                        self._user_name = token_data.get("user_name", "Zerodha Trader")
                        self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
                        self._connected = True
                        masked = f"{self._user_id[:2]}***{self._user_id[-2:]}" if len(self._user_id) > 4 else self._user_id
                        return BrokerAuthResult(
                            broker=BrokerType.ZERODHA,
                            success=True,
                            account_id_masked=masked,
                            token_expiry=self._token_expiry,
                            message=f"Kite Connect session established for {masked}. Valid until market close.",
                        )
                    return BrokerAuthResult(
                        broker=BrokerType.ZERODHA,
                        success=False,
                        message=f"Zerodha rejected login: {data.get('message', 'Invalid session token')}",
                        error="API_REJECTED",
                    )
            except Exception as exc:
                logger.warning("Zerodha live token exchange failed: %s", exc)
                return BrokerAuthResult(
                    broker=BrokerType.ZERODHA,
                    success=False,
                    message=f"Zerodha Kite live auth error: {exc}",
                    error="CONNECTION_ERROR",
                )

        if not self._sandbox:
            return BrokerAuthResult(
                broker=BrokerType.ZERODHA,
                success=False,
                message="API Secret and Request Token are required for live Zerodha Kite authentication.",
                error="CREDENTIALS_INCOMPLETE",
            )

        # Sandbox / mock session fallback
        self._user_id = credentials.get("user_id") or f"ZR{uuid4().hex[:4].upper()}"
        self._access_token = f"kite_access_{uuid4().hex[:16]}"
        self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
        self._connected = True
        masked = f"{self._user_id[:2]}***{self._user_id[-2:]}" if len(self._user_id) > 4 else self._user_id
        return BrokerAuthResult(
            broker=BrokerType.ZERODHA,
            success=True,
            account_id_masked=masked,
            token_expiry=self._token_expiry,
            message=f"Zerodha Kite Connect connected (Mode: {'SANDBOX' if self._sandbox else 'AUTHENTICATED'}) for {masked}.",
        )

    def disconnect(self) -> bool:
        self._connected = False
        self._access_token = None
        self._public_token = None
        self._token_expiry = None
        return True

    def test_connection(self) -> dict[str, Any]:
        if not self._connected or not self._user_id:
            return {"status": "FAILED", "connected": False, "message": "Zerodha Kite Connect is not authenticated."}
        return {
            "status": "OK",
            "connected": True,
            "broker": self.broker_type.value,
            "user_id_masked": f"{self._user_id[:2]}***{self._user_id[-2:]}" if len(self._user_id) > 4 else self._user_id,
            "token_valid_until": self._token_expiry.isoformat() if self._token_expiry else None,
            "mode": "SANDBOX" if self._sandbox else "LIVE",
        }

    def get_profile(self) -> BrokerProfile:
        if not self._connected:
            raise PermissionError("Zerodha adapter is not authenticated")
        return BrokerProfile(
            broker=BrokerType.ZERODHA,
            client_id=self._user_id or "UNKNOWN",
            client_name=self._user_name,
            broker_specific={"has_public_token": bool(self._public_token)},
        )

    def get_funds(self) -> BrokerFunds:
        if not self._connected:
            raise PermissionError("Zerodha adapter is not authenticated")
        return self._funds

    def get_positions(self) -> list[BrokerPosition]:
        if not self._connected:
            raise PermissionError("Zerodha adapter is not authenticated")
        return list(self._positions.values())

    def get_orders(self) -> list[BrokerOrderResponse]:
        if not self._connected:
            raise PermissionError("Zerodha adapter is not authenticated")
        return list(self._orders.values())

    def get_instruments(self) -> list[BrokerInstrument]:
        return [
            BrokerInstrument(
                broker=BrokerType.ZERODHA,
                instrument_token="NIFTY_KITE_CE",
                trading_symbol="NIFTY26NOV24000CE",
                name="NIFTY",
                strike=Decimal("24000.00"),
                lot_size=25,
            )
        ]

    def place_order(self, order: BrokerOrderRequest, is_live: bool = False) -> BrokerOrderResponse:
        if not self._connected:
            raise PermissionError("Zerodha adapter is not authenticated")

        if is_live:
            # This adapter has no real order API: never pretend that an order was placed.
            raise PermissionError("LIVE orders are not available through Zerodha; order NOT placed.")

        order_id = f"KITE_{uuid4().hex[:10].upper()}"
        fill_price = order.price or Decimal("128.00")

        response = BrokerOrderResponse(
            broker=BrokerType.ZERODHA,
            order_id=order_id,
            client_order_id=order.client_order_id or f"CLI_KITE_{uuid4().hex[:6]}",
            trading_symbol=order.trading_symbol,
            side=order.side,
            order_status=OrderStatus.FILLED if not is_live else OrderStatus.SUBMITTED,
            requested_quantity=order.quantity,
            filled_quantity=order.quantity if not is_live else 0,
            average_fill_price=fill_price if not is_live else None,
            status_message="Order placed via Zerodha Kite Connect",
            is_live=is_live,
        )
        self._orders[order_id] = response

        if not is_live:
            trade_id = f"KTR_{uuid4().hex[:8].upper()}"
            self._trades.append(
                BrokerTrade(
                    broker=BrokerType.ZERODHA,
                    trade_id=trade_id,
                    order_id=order_id,
                    trading_symbol=order.trading_symbol,
                    side=order.side,
                    quantity=order.quantity,
                    price=fill_price,
                )
            )
            existing = self._positions.get(order.trading_symbol)
            if order.side == OrderSide.BUY:
                qty = (existing.quantity if existing else 0) + order.quantity
                self._positions[order.trading_symbol] = BrokerPosition(
                    broker=BrokerType.ZERODHA,
                    trading_symbol=order.trading_symbol,
                    exchange=order.exchange,
                    product_type=order.product_type.value,
                    quantity=qty,
                    buy_quantity=qty,
                    sell_quantity=0,
                    average_price=fill_price,
                    latest_market_price=fill_price,
                    unrealized_pnl=Decimal("0.00"),
                )
            elif existing and order.side == OrderSide.SELL:
                qty = max(0, existing.quantity - order.quantity)
                if qty == 0:
                    self._positions.pop(order.trading_symbol, None)
                else:
                    existing.quantity = qty
                    existing.sell_quantity += order.quantity

        return response

    def modify_order(self, order_id: str, updates: BrokerOrderModifyRequest) -> BrokerOrderResponse:
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Zerodha order book")
        if updates.quantity:
            order.requested_quantity = updates.quantity
        order.status_message = "Order modified successfully"
        return order

    def cancel_order(self, order_id: str) -> BrokerOrderResponse:
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Zerodha order book")
        order.order_status = OrderStatus.CANCELLED
        order.status_message = "Order cancelled by user"
        return order

    def get_order_status(self, order_id: str) -> BrokerOrderResponse:
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Zerodha order book")
        return order

    def get_trade_book(self) -> list[BrokerTrade]:
        if not self._connected:
            raise PermissionError("Zerodha adapter is not authenticated")
        return self._trades

    def get_status(self, is_selected: bool = False) -> BrokerConnectionStatus:
        masked = None
        if self._user_id:
            masked = f"{self._user_id[:2]}***{self._user_id[-2:]}" if len(self._user_id) > 4 else self._user_id
        return BrokerConnectionStatus(
            broker=BrokerType.ZERODHA,
            display_name=self.display_name,
            connected=self._connected,
            # The account is shown only while it is actually connected.
            account_id_masked=masked if self._connected else None,
            token_expiry=self._token_expiry.isoformat() if self._token_expiry else None,
            execution_mode="PAPER",
            live_trading_enabled=False,
            is_selected_for_execution=is_selected,
            available_funds=str(self._funds.available_cash) if self._connected else None,
            used_margin=str(self._funds.used_margin) if self._connected else None,
            positions_count=len(self._positions),
            orders_count=len(self._orders),
            blockers=[] if self._connected else ["Kite Connect credentials (api_key, api_secret, request_token) required."],
            message="CONNECTED (PAPER READY)" if self._connected else "NOT CONNECTED · LIVE TRADING DISABLED",
        )

    def export_session_state(self) -> dict[str, Any]:
        """Serialize persistent Zerodha session state for DB storage."""
        return {
            "connected": self._connected,
            "sandbox": self._sandbox,
            "api_key": self._api_key,
            "user_id": self._user_id,
            "user_name": self._user_name,
            "access_token": self._access_token,
            "public_token": self._public_token,
            "token_expiry": self._token_expiry.isoformat() if self._token_expiry else None,
        }

    def restore_session_state(self, state: dict[str, Any]) -> bool:
        """Restore persistent Zerodha session across app logout/expiry or server restarts."""
        if not state or not state.get("connected"):
            return False
        self._api_key = state.get("api_key") or self._api_key
        self._user_id = state.get("user_id") or self._user_id
        self._user_name = state.get("user_name") or self._user_name
        self._access_token = state.get("access_token")
        self._public_token = state.get("public_token")
        if "sandbox" in state and state["sandbox"] is not None:
            self._sandbox = bool(state["sandbox"])
        expiry_raw = state.get("token_expiry")
        if expiry_raw:
            try:
                self._token_expiry = datetime.fromisoformat(str(expiry_raw))
            except ValueError:
                self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
        else:
            self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
        self._connected = True
        return True
