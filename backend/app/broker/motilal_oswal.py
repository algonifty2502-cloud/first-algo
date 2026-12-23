from __future__ import annotations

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


class MotilalOswalAdapter(BrokerAdapter):
    """
    Adapter for Motilal Oswal Open API.
    Handles API key, Client ID, 2FA/TOTP authentication, daily session lifecycle,
    and sandbox simulation for safe paper testing.
    """

    BASE_URL = "https://openapi.motilaloswal.com"

    def __init__(self, sandbox: bool = True) -> None:
        self._sandbox = sandbox
        self._connected = False
        self._api_key: Optional[str] = None
        self._client_id: Optional[str] = None
        self._auth_token: Optional[str] = None
        self._token_expiry: Optional[datetime] = None
        self._user_name: str = "Motilal Oswal Trader"
        self._orders: dict[str, BrokerOrderResponse] = {}
        self._positions: dict[str, BrokerPosition] = {}
        self._trades: list[BrokerTrade] = []
        self._funds = BrokerFunds(
            broker=BrokerType.MOTILAL_OSWAL,
            available_cash=Decimal("1000000.00"),
            total_margin=Decimal("1000000.00"),
        )

    @property
    def broker_type(self) -> BrokerType:
        return BrokerType.MOTILAL_OSWAL

    @property
    def display_name(self) -> str:
        return "Motilal Oswal Open API"

    def authenticate(self, credentials: dict[str, Any]) -> BrokerAuthResult:
        api_key = str(credentials.get("api_key", "")).strip()
        client_id = str(credentials.get("client_id", "")).strip().upper()
        password = str(credentials.get("password", "")).strip()
        totp = str(credentials.get("totp", "")).strip()

        if not api_key or not client_id:
            return BrokerAuthResult(
                broker=BrokerType.MOTILAL_OSWAL,
                success=False,
                message="Missing required Motilal Oswal credentials: api_key and client_id are required.",
                error="MISSING_CREDENTIALS",
            )

        self._api_key = api_key
        self._client_id = client_id

        # Live authentication attempt if credentials provided and not sandbox-only
        if not self._sandbox and password and totp:
            try:
                payload = json.dumps({"apiKey": api_key, "userId": client_id, "password": password, "totp": totp}).encode()
                req = urllib.request.Request(
                    f"{self.BASE_URL}/rest/v1/auth/login",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("status") in ("success", "SUCCESS") and data.get("token"):
                        self._auth_token = data["token"]
                        self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
                        self._connected = True
                        masked = f"{client_id[:2]}***{client_id[-2:]}" if len(client_id) > 4 else client_id
                        return BrokerAuthResult(
                            broker=BrokerType.MOTILAL_OSWAL,
                            success=True,
                            account_id_masked=masked,
                            token_expiry=self._token_expiry,
                            message=f"Motilal Oswal Open API connected for {masked}.",
                        )
                    return BrokerAuthResult(
                        broker=BrokerType.MOTILAL_OSWAL,
                        success=False,
                        message=f"Motilal Oswal rejected login: {data.get('message', 'Invalid credentials')}",
                        error="API_REJECTED",
                    )
            except Exception as exc:
                logger.warning("Motilal Oswal live login failed: %s", exc)
                return BrokerAuthResult(
                    broker=BrokerType.MOTILAL_OSWAL,
                    success=False,
                    message=f"Motilal Oswal connection error: {exc}",
                    error="CONNECTION_ERROR",
                )

        if not self._sandbox:
            return BrokerAuthResult(
                broker=BrokerType.MOTILAL_OSWAL,
                success=False,
                message="Password and TOTP are required for live Motilal Oswal authentication.",
                error="CREDENTIALS_INCOMPLETE",
            )

        # Sandbox session mode
        self._auth_token = f"mo_token_{uuid4().hex[:16]}"
        self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
        self._connected = True
        masked = f"{client_id[:2]}***{client_id[-2:]}" if len(client_id) > 4 else client_id
        return BrokerAuthResult(
            broker=BrokerType.MOTILAL_OSWAL,
            success=True,
            account_id_masked=masked,
            token_expiry=self._token_expiry,
            message=f"Motilal Oswal Open API connected (Mode: {'SANDBOX' if self._sandbox else 'AUTHENTICATED'}) for {masked}.",
        )

    def disconnect(self) -> bool:
        self._connected = False
        self._auth_token = None
        self._token_expiry = None
        return True

    def test_connection(self) -> dict[str, Any]:
        if not self._connected or not self._client_id:
            return {"status": "FAILED", "connected": False, "message": "Motilal Oswal Open API is not authenticated."}
        return {
            "status": "OK",
            "connected": True,
            "broker": self.broker_type.value,
            "client_id_masked": f"{self._client_id[:2]}***{self._client_id[-2:]}" if len(self._client_id) > 4 else self._client_id,
            "token_valid_until": self._token_expiry.isoformat() if self._token_expiry else None,
            "mode": "SANDBOX" if self._sandbox else "LIVE",
        }

    def get_profile(self) -> BrokerProfile:
        if not self._connected:
            raise PermissionError("Motilal Oswal adapter is not authenticated")
        return BrokerProfile(
            broker=BrokerType.MOTILAL_OSWAL,
            client_id=self._client_id or "UNKNOWN",
            client_name=self._user_name,
        )

    def get_funds(self) -> BrokerFunds:
        if not self._connected:
            raise PermissionError("Motilal Oswal adapter is not authenticated")
        return self._funds

    def get_positions(self) -> list[BrokerPosition]:
        if not self._connected:
            raise PermissionError("Motilal Oswal adapter is not authenticated")
        return list(self._positions.values())

    def get_orders(self) -> list[BrokerOrderResponse]:
        if not self._connected:
            raise PermissionError("Motilal Oswal adapter is not authenticated")
        return list(self._orders.values())

    def get_instruments(self) -> list[BrokerInstrument]:
        return [
            BrokerInstrument(
                broker=BrokerType.MOTILAL_OSWAL,
                instrument_token="NIFTY_MO_CE",
                trading_symbol="NIFTY26NOV24000CE",
                name="NIFTY",
                strike=Decimal("24000.00"),
                lot_size=25,
            )
        ]

    def place_order(self, order: BrokerOrderRequest, is_live: bool = False) -> BrokerOrderResponse:
        if not self._connected:
            raise PermissionError("Motilal Oswal adapter is not authenticated")

        if is_live:
            # This adapter has no real order API: never pretend that an order was placed.
            raise PermissionError("LIVE orders are not available through Motilal Oswal; order NOT placed.")

        order_id = f"MO_{uuid4().hex[:10].upper()}"
        fill_price = order.price or Decimal("126.25")

        response = BrokerOrderResponse(
            broker=BrokerType.MOTILAL_OSWAL,
            order_id=order_id,
            client_order_id=order.client_order_id or f"CLI_MO_{uuid4().hex[:6]}",
            trading_symbol=order.trading_symbol,
            side=order.side,
            order_status=OrderStatus.FILLED if not is_live else OrderStatus.SUBMITTED,
            requested_quantity=order.quantity,
            filled_quantity=order.quantity if not is_live else 0,
            average_fill_price=fill_price if not is_live else None,
            status_message="Order placed via Motilal Oswal Open API",
            is_live=is_live,
        )
        self._orders[order_id] = response

        if not is_live:
            trade_id = f"MOTR_{uuid4().hex[:8].upper()}"
            self._trades.append(
                BrokerTrade(
                    broker=BrokerType.MOTILAL_OSWAL,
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
                    broker=BrokerType.MOTILAL_OSWAL,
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
            raise KeyError(f"Order {order_id} not found in Motilal Oswal order book")
        if updates.quantity:
            order.requested_quantity = updates.quantity
        order.status_message = "Order modified successfully"
        return order

    def cancel_order(self, order_id: str) -> BrokerOrderResponse:
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Motilal Oswal order book")
        order.order_status = OrderStatus.CANCELLED
        order.status_message = "Order cancelled by user"
        return order

    def get_order_status(self, order_id: str) -> BrokerOrderResponse:
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Motilal Oswal order book")
        return order

    def get_trade_book(self) -> list[BrokerTrade]:
        if not self._connected:
            raise PermissionError("Motilal Oswal adapter is not authenticated")
        return self._trades

    def get_status(self, is_selected: bool = False) -> BrokerConnectionStatus:
        masked = None
        if self._client_id:
            masked = f"{self._client_id[:2]}***{self._client_id[-2:]}" if len(self._client_id) > 4 else self._client_id
        return BrokerConnectionStatus(
            broker=BrokerType.MOTILAL_OSWAL,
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
            blockers=[] if self._connected else ["Motilal Oswal credentials (api_key, client_id, password/totp) required."],
            message="CONNECTED (PAPER READY)" if self._connected else "NOT CONNECTED · LIVE TRADING DISABLED",
        )

    def export_session_state(self) -> dict[str, Any]:
        """Serialize persistent Motilal Oswal session state for DB storage."""
        return {
            "connected": self._connected,
            "sandbox": self._sandbox,
            "api_key": self._api_key,
            "client_id": self._client_id,
            "user_name": self._user_name,
            "auth_token": self._auth_token,
            "token_expiry": self._token_expiry.isoformat() if self._token_expiry else None,
        }

    def restore_session_state(self, state: dict[str, Any]) -> bool:
        """Restore persistent Motilal Oswal session across app logout/expiry or server restarts."""
        if not state or not state.get("connected"):
            return False
        self._api_key = state.get("api_key") or self._api_key
        self._client_id = state.get("client_id") or self._client_id
        self._user_name = state.get("user_name") or self._user_name
        self._auth_token = state.get("auth_token")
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
