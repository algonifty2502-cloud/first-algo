from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import struct
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional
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
    OrderOutcomeUnknown,
    OrderSide,
    OrderStatus,
)
from app.broker import proxy as broker_proxy
from app.core.config import get_settings

logger = logging.getLogger(__name__)


def compute_totp(secret: str) -> str:
    """Compute the 6-digit TOTP from the secret key, or pass through a 6-digit code.
    An undecodable secret gives "" (login then fails cleanly): the secret itself is never sent."""
    cleaned = secret.strip().upper().replace(" ", "")
    if cleaned.isdigit() and len(cleaned) == 6:
        return cleaned
    try:
        padded = cleaned + "=" * (-len(cleaned) % 8)
        key = base64.b32decode(padded, casefold=True)
        counter = int(time.time() // 30)
        msg = struct.pack(">Q", counter)
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1000000
        return f"{code:06d}"
    except Exception as exc:
        logger.warning("Could not compute TOTP from the secret key (%s); it is not a valid base32 key", type(exc).__name__)
        return ""


_IST = timezone(timedelta(hours=5, minutes=30))
# Angel One reply codes meaning the login itself is no longer valid.
SESSION_ERROR_CODES = {"AG8001", "AG8002", "AG8003", "AB1010", "AB8050", "AB8051"}


def session_end(login_at: Optional[datetime] = None) -> datetime:
    """A SmartAPI login stays valid until the next midnight IST."""
    day = (login_at or datetime.now(timezone.utc)).astimezone(_IST).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=_IST).astimezone(timezone.utc)


class AngelOneAdapter(BrokerAdapter):
    """
    Adapter for Angel One SmartAPI.
    Supports official REST endpoints for loginByPassword, getProfile, getRMS,
    getPosition, getOrderBook, market quote, and WebSocket 2.0 streaming.
    """

    BASE_URL = "https://apiconnect.angelone.in"
    WS_URL = "wss://smartapisocket.angelone.in/smart-stream"

    def __init__(self, sandbox: bool = True) -> None:
        self._sandbox = sandbox
        self._live_authenticated = False
        self._connected = False
        self._jwt_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._token_expiry: Optional[datetime] = None
        self._api_key: Optional[str] = None
        self._client_code: Optional[str] = None
        self._client_name: str = "Angel One Client"
        # Optional per-user outbound proxy (VPS with the static IP registered in SmartAPI).
        self._proxy: Optional[dict[str, Any]] = None
        self._proxy_opener: Optional[broker_proxy.ProxySession] = None
        self._orders: dict[str, BrokerOrderResponse] = {}
        # orderid -> uniqueorderid, needed by the individual order status API (10 requests/second;
        # the order book allows only 1 request/second).
        self._unique_order_ids: dict[str, str] = {}
        # Order book and positions: 1 request / second each. Every reader (orders, checks, dashboard)
        # takes a time slot, and the dashboard reuses a reply that is only a moment old.
        self._read_lock = threading.Lock()
        self._next_read_at: dict[str, float] = {}
        self._last_read: dict[str, tuple[float, dict[str, Any]]] = {}
        # Called after Angel One issued new tokens for the running session (saves them).
        self.on_session_refreshed: Optional[Callable[[], None]] = None
        self._positions: dict[str, BrokerPosition] = {}
        self._trades: list[BrokerTrade] = []
        self._funds = BrokerFunds(
            broker=BrokerType.ANGEL_ONE,
            available_cash=Decimal("500000.00"),
            total_margin=Decimal("500000.00"),
        )

    @property
    def broker_type(self) -> BrokerType:
        return BrokerType.ANGEL_ONE

    def set_proxy(self, cfg: Optional[dict[str, Any]]) -> None:
        """Route this user's SmartAPI REST requests through cfg, or directly when cfg is None."""
        if self._proxy_opener is not None:
            self._proxy_opener.close()
        self._proxy = dict(cfg) if cfg else None
        self._proxy_opener = broker_proxy.ProxySession(self._proxy) if self._proxy else None

    @property
    def proxy_display(self) -> Optional[str]:
        return broker_proxy.describe(self._proxy)

    def _static_ip(self) -> str:
        # The IP Angel One sees: the user's proxy, else the configured IP, else this server's real one.
        return (
            broker_proxy.public_ip_header(self._proxy)
            or (get_settings().angel_one_static_ip or "").strip()
            or broker_proxy.detected_public_ip()
        )

    def _open(self, req: urllib.request.Request, timeout: float):
        """Open a SmartAPI request through the user's proxy when one is set, else directly."""
        if self._proxy_opener is not None:
            return self._proxy_opener.open(req, timeout=timeout)
        return urllib.request.urlopen(req, timeout=timeout)

    @property
    def display_name(self) -> str:
        return "Angel One SmartAPI"

    def authenticate(self, credentials: dict[str, Any] | None = None) -> BrokerAuthResult:
        """Log in. A login that fails leaves an already connected session exactly as it was."""
        before = (self._api_key, self._client_code, self._proxy) if self._connected else None
        result: Optional[BrokerAuthResult] = None
        try:
            result = self._authenticate(credentials)
            return result
        finally:
            if before is not None and (result is None or not result.success):
                self._api_key, self._client_code = before[0], before[1]
                if self._proxy != before[2]:
                    self.set_proxy(before[2])

    def _authenticate(self, credentials: dict[str, Any] | None = None) -> BrokerAuthResult:
        settings = get_settings()
        if credentials is None:
            api_key = str(settings.angel_one_api_key or "").strip()
            client_code = str(settings.angel_one_client_code or "").strip().upper()
            password = str(settings.angel_one_pin or "").strip()
            totp_raw = str(settings.angel_one_totp_key or "").strip()
        else:
            api_key = str(credentials.get("api_key") or "").strip()
            client_code = str(credentials.get("client_code") or "").strip().upper()
            password = str(credentials.get("password") or "").strip()
            totp_raw = str(credentials.get("totp") or "").strip()
            if "proxy" in credentials:
                self.set_proxy(credentials.get("proxy"))

        if not api_key or not client_code:
            return BrokerAuthResult(
                broker=BrokerType.ANGEL_ONE,
                success=False,
                message="Missing required Angel One credentials: api_key and client_code are mandatory.",
                error="INVALID_CREDENTIALS",
            )

        self._api_key = api_key
        self._client_code = client_code

        # Attempt official live SmartAPI login if credentials provided
        if password and totp_raw:
            totp_code = compute_totp(totp_raw)
            if not totp_code:
                return BrokerAuthResult(
                    broker=BrokerType.ANGEL_ONE,
                    success=False,
                    message="TOTP is not valid: enter the 6-digit code or the TOTP secret key from Angel One.",
                    error="INVALID_TOTP",
                )
            static_ip = self._static_ip()
            try:
                payload = json.dumps({"clientcode": client_code, "password": password, "totp": totp_code}).encode()
                req = urllib.request.Request(
                    f"{self.BASE_URL}/rest/auth/angelbroking/user/v1/loginByPassword",
                    data=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "X-UserType": "USER",
                        "X-SourceID": "WEB",
                        "X-ClientLocalIP": "127.0.0.1",
                        "X-ClientPublicIP": static_ip,
                        "X-MACAddress": "fe80::1",
                        "X-PrivateKey": api_key,
                    },
                    method="POST",
                )
                with self._open(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("status") and data.get("data"):
                        tokens = data["data"]
                        self._jwt_token = tokens.get("jwtToken")
                        self._refresh_token = tokens.get("refreshToken")
                        self._feed_token = tokens.get("feedToken")
                        self._token_expiry = session_end()
                        self._connected = True
                        self._live_authenticated = True
                        masked = f"{client_code[:2]}***{client_code[-2:]}" if len(client_code) > 4 else client_code
                        logger.info("Angel One SmartAPI authenticated successfully for %s", masked)
                        # Populate client profile in background so connect returns immediately
                        def _bg_fetch_profile() -> None:
                            try:
                                prof = self.fetch_profile()
                                if prof.get("data") and prof["data"].get("name"):
                                    self._client_name = prof["data"]["name"]
                            except Exception:
                                pass

                        threading.Thread(target=_bg_fetch_profile, daemon=True).start()

                        # Auto-start live WebSocket feed on successful authentication
                        try:
                            from app.market_data.routes import start_angel_one_feed_from_broker
                            feed_res = start_angel_one_feed_from_broker(adapter=self)
                            logger.info("Angel One feed auto-start result: %s", feed_res)
                        except Exception as feed_err:
                            logger.warning("Could not auto-start feed on broker connect: %s", feed_err)

                        return BrokerAuthResult(
                            broker=BrokerType.ANGEL_ONE,
                            success=True,
                            account_id_masked=masked,
                            token_expiry=self._token_expiry,
                            message=f"Angel One SmartAPI LIVE authenticated successfully for {masked}. Live data feed starting.",
                        )
                    else:
                        err_msg = data.get("message", "Authentication rejected by Angel One")
                        logger.warning("Angel One authentication failed: %s", err_msg)
                        return BrokerAuthResult(
                            broker=BrokerType.ANGEL_ONE,
                            success=False,
                            message=f"Angel One rejected login: {err_msg}",
                            error="API_REJECTED",
                        )
            except Exception as exc:
                logger.warning("Angel One live auth request failed: %s", exc)
                return BrokerAuthResult(
                    broker=BrokerType.ANGEL_ONE,
                    success=False,
                    message=f"Angel One SmartAPI connection error: {exc}",
                    error="CONNECTION_ERROR",
                )

        # Fallback to simulated sandbox mode only if in pure sandbox mode without live password
        if self._sandbox:
            self._jwt_token = f"ao_sim_jwt_{uuid4().hex[:12]}"
            self._feed_token = f"ao_sim_feed_{uuid4().hex[:12]}"
            self._token_expiry = datetime.now(timezone.utc) + timedelta(days=3650)
            self._connected = True
            masked = f"{client_code[:2]}***{client_code[-2:]}" if len(client_code) > 4 else client_code
            return BrokerAuthResult(
                broker=BrokerType.ANGEL_ONE,
                success=True,
                account_id_masked=masked,
                token_expiry=self._token_expiry,
                message=f"Angel One SmartAPI connected (Mode: SANDBOX) for {masked}.",
            )

        return BrokerAuthResult(
            broker=BrokerType.ANGEL_ONE,
            success=False,
            message="PIN and TOTP are required for live Angel One SmartAPI authentication.",
            error="CREDENTIALS_INCOMPLETE",
        )

    def _refresh_jwt_token(self) -> bool:
        """Refresh Angel One JWT using saved refresh_token without requiring manual re-login."""
        if not self._refresh_token or not self._api_key:
            return False
        try:
            static_ip = self._static_ip()
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-UserType": "USER",
                "X-SourceID": "WEB",
                "X-ClientLocalIP": "127.0.0.1",
                "X-ClientPublicIP": static_ip,
                "X-MACAddress": "fe80::1",
                "X-PrivateKey": self._api_key,
            }
            if self._jwt_token:
                headers["Authorization"] = (
                    self._jwt_token if self._jwt_token.startswith("Bearer ") else f"Bearer {self._jwt_token}"
                )
            req = urllib.request.Request(
                f"{self.BASE_URL}/rest/auth/angelbroking/jwt/v1/generateTokens",
                data=json.dumps({"refreshToken": self._refresh_token}).encode(),
                headers=headers,
                method="POST",
            )
            with self._open(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                if data.get("status") and data.get("data"):
                    tokens = data["data"]
                    self._jwt_token = tokens.get("jwtToken") or self._jwt_token
                    self._refresh_token = tokens.get("refreshToken") or self._refresh_token
                    self._feed_token = tokens.get("feedToken") or self._feed_token
                    self._token_expiry = session_end()
                    if self.on_session_refreshed is not None:
                        try:
                            self.on_session_refreshed()
                        except Exception as exc:
                            logger.warning("Refreshed Angel One session not saved: %s", exc)
                    return True
        except Exception as exc:
            logger.warning("Angel One JWT token refresh failed: %s", exc)
        return False

    def _smartapi_request(self, path: str, payload: dict | None = None, method: str = "GET", timeout: float = 10.0) -> dict[str, Any]:
        """Execute an authenticated request against official Angel One SmartAPI endpoints."""
        if not self._connected or not self._jwt_token or not self._api_key:
            raise PermissionError("Angel One SmartAPI is not authenticated")

        static_ip = self._static_ip()

        def _do_request() -> dict[str, Any]:
            assert self._jwt_token is not None and self._api_key is not None
            auth_header = self._jwt_token if self._jwt_token.startswith("Bearer ") else f"Bearer {self._jwt_token}"
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": auth_header,
                "X-PrivateKey": self._api_key,
                "X-UserType": "USER",
                "X-SourceID": "WEB",
                "X-ClientLocalIP": "127.0.0.1",
                "X-ClientPublicIP": static_ip,
                "X-MACAddress": "fe80::1",
            }
            data_bytes = json.dumps(payload).encode() if payload is not None else None
            req = urllib.request.Request(
                f"{self.BASE_URL}{path}",
                data=data_bytes,
                headers=headers,
                method=method,
            )
            with self._open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())

        try:
            data = _do_request()
            # The API gateway answers {success: false, errorCode: "AG8001"} for a bad/expired token.
            err_code = str(data.get("errorcode") or data.get("errorCode") or "")
            if err_code in {"AG8001", "AG8002", "AG8003", "AB1010"} and self._refresh_token and self._refresh_jwt_token():
                data = _do_request()
            return data
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and self._refresh_token and self._refresh_jwt_token():
                return _do_request()
            raise

    def fetch_profile(self) -> dict[str, Any]:
        """Fetch actual user profile from Angel One."""
        return self._smartapi_request("/rest/secure/angelbroking/user/v1/getProfile")

    def fetch_rms(self) -> dict[str, Any]:
        """Fetch actual RMS / funds from Angel One."""
        return self._smartapi_request("/rest/secure/angelbroking/user/v1/getRMS")

    def fetch_holdings(self) -> dict[str, Any]:
        """Fetch user holdings."""
        return self._smartapi_request("/rest/secure/angelbroking/portfolio/v1/getAllHolding")

    _READ_GAP_SECONDS = 1.05

    def _paced_read(self, name: str) -> dict[str, Any]:
        with self._read_lock:
            now = time.monotonic()
            slot = max(now, self._next_read_at.get(name, 0.0))
            self._next_read_at[name] = slot + self._READ_GAP_SECONDS
        if slot > now:
            time.sleep(slot - now)
        res = self._smartapi_request(f"/rest/secure/angelbroking/order/v1/{name}")
        if self._reply_error(res) is None:
            self._last_read[name] = (time.monotonic(), res)
        return res

    def has_recent_positions(self) -> bool:
        """fetch_net_quantity(quick=True) would answer at once, without a request."""
        hit = self._last_read.get("getPosition")
        return hit is not None and time.monotonic() - hit[0] < self._READ_GAP_SECONDS

    def recent_or_fetch(self, name: str, max_age_seconds: float = 2.5) -> dict[str, Any]:
        """For display only: a reply another reader just got, else a new request."""
        hit = self._last_read.get(name)
        if hit is not None and time.monotonic() - hit[0] < max_age_seconds:
            return hit[1]
        return self._paced_read(name)

    def fetch_positions(self) -> dict[str, Any]:
        """Fetch open & closed positions."""
        return self._paced_read("getPosition")

    def fetch_order_book(self) -> dict[str, Any]:
        """Fetch order book from Angel One."""
        return self._paced_read("getOrderBook")

    def fetch_trade_book(self) -> dict[str, Any]:
        """Fetch trade book from Angel One."""
        return self._smartapi_request("/rest/secure/angelbroking/order/v1/getTradeBook")

    def fetch_quote(self, mode: str = "LTP", exchange: str = "NSE", token: str = "26000") -> dict[str, Any]:
        """
        Fetch market quote for instrument token.
        Token 26000 = NIFTY 50 Index.
        Modes: LTP, OHLC, FULL.
        """
        payload = {"mode": mode, "exchangeTokens": {exchange: [token]}}
        return self._smartapi_request("/rest/secure/angelbroking/market/v1/quote/", payload=payload, method="POST")

    def fetch_historical_candles(
        self,
        exchange: str = "NSE",
        symbol_token: str = "26000",
        interval: str = "FIVE_MINUTE",
        from_date: str = "",
        to_date: str = "",
        live: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Fetch historical candle data from official Angel One SmartAPI.
        Intervals: ONE_MINUTE, FIVE_MINUTE, FIFTEEN_MINUTE, ONE_DAY.
        Dates format: "YYYY-MM-DD HH:MM" (IST).
        live=True (a user trading LIVE): use the real session although the adapter was created in
        sandbox mode, as every adapter is.
        """
        if not self._connected or (self._sandbox and not (live and self._live_authenticated)):
            return []
        if not from_date or not to_date:
            now = datetime.now(_IST)
            to_date = now.strftime("%Y-%m-%d %H:%M")
            from_date = (now - timedelta(days=5)).strftime("%Y-%m-%d %H:%M")

        payload = {
            "exchange": exchange,
            "symboltoken": str(symbol_token),
            "interval": interval,
            "fromdate": from_date,
            "todate": to_date,
        }
        try:
            res = self._smartapi_request(
                "/rest/secure/angelbroking/historical/v1/getCandleData",
                payload=payload,
                method="POST",
            )
            if res.get("status") and res.get("data"):
                candles = []
                for item in res["data"]:
                    if len(item) >= 5:
                        candles.append({
                            "timestamp": item[0],
                            "open": float(item[1]),
                            "high": float(item[2]),
                            "low": float(item[3]),
                            "close": float(item[4]),
                            "volume": int(item[5]) if len(item) > 5 else 0,
                        })
                return candles
        except Exception as exc:
            logger.warning("Angel One fetch_historical_candles error for token %s: %s", symbol_token, exc)
        return []

    def disconnect(self) -> bool:
        self._connected = False
        self._live_authenticated = False
        self._jwt_token = None
        self._refresh_token = None
        self._feed_token = None
        self._token_expiry = None
        return True

    def test_connection(self) -> dict[str, Any]:
        if not self._connected or not self._client_code:
            return {"status": "FAILED", "connected": False, "message": "Angel One is not authenticated."}
        if self._live_authenticated:
            problem = self.session_problem()
            if problem:
                return {"status": "FAILED", "connected": False, "broker": self.broker_type.value, "message": problem}
        return {
            "status": "OK",
            "connected": True,
            "broker": self.broker_type.value,
            "client_code_masked": f"{self._client_code[:2]}***{self._client_code[-2:]}" if len(self._client_code) > 4 else self._client_code,
            "token_valid_until": self._token_expiry.isoformat() if self._token_expiry else None,
            "mode": "LIVE" if self._live_authenticated or not self._sandbox else "SANDBOX",
        }

    @property
    def session_expired(self) -> bool:
        return bool(self._live_authenticated and self._token_expiry and datetime.now(timezone.utc) >= self._token_expiry)

    def session_problem(self, timeout: float = 6.0) -> Optional[str]:
        """Ask Angel One (one small request, through the proxy) whether this login works. None = fine."""
        if not self.can_place_real_orders:
            return "Angel One has no live login: connect it with PIN and TOTP."
        via = f" through proxy {self.proxy_display}" if self._proxy else ""
        try:
            res = self._smartapi_request("/rest/secure/angelbroking/user/v1/getProfile", timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return "Angel One login has expired: connect it again in Multi-Broker."
            if exc.code in (403, 429):
                return None  # too many requests right now: the login itself was not refused
            return f"Angel One answered HTTP {exc.code}{via}."
        except Exception as exc:
            return f"Angel One cannot be reached{via}: {exc}"
        err = self._reply_error(res)
        if err is None:
            return None
        code = str(res.get("errorcode") or res.get("errorCode") or "") if isinstance(res, dict) else ""
        if code in SESSION_ERROR_CODES:
            return f"Angel One login has expired ({code}): connect it again in Multi-Broker."
        return f"Angel One refused the check: {err}"

    def get_profile(self) -> BrokerProfile:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        return BrokerProfile(
            broker=BrokerType.ANGEL_ONE,
            client_id=self._client_code or "UNKNOWN",
            client_name=self._client_name,
            broker_specific={"feed_token_available": bool(self._feed_token)},
        )

    def get_funds(self) -> BrokerFunds:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        return self._funds

    def get_positions(self) -> list[BrokerPosition]:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        return list(self._positions.values())

    def get_orders(self) -> list[BrokerOrderResponse]:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        return list(self._orders.values())

    def get_instruments(self) -> list[BrokerInstrument]:
        return [
            BrokerInstrument(
                broker=BrokerType.ANGEL_ONE,
                instrument_token="NIFTY_ATM_CE",
                trading_symbol="NIFTY26NOV24000CE",
                name="NIFTY",
                strike=Decimal("24000.00"),
                lot_size=25,
            )
        ]

    # ------------------------------------------------------------------
    # LIVE order execution (real SmartAPI calls -> reflected in demat)
    # ------------------------------------------------------------------

    _PRODUCT_MAP = {"MIS": "INTRADAY", "NRML": "CARRYFORWARD", "CNC": "DELIVERY"}
    _ORDER_TYPE_MAP = {"MARKET": "MARKET", "LIMIT": "LIMIT", "SL": "STOPLOSS_LIMIT", "SL_M": "STOPLOSS_MARKET"}

    @property
    def can_place_real_orders(self) -> bool:
        return bool(
            self._connected
            and self._jwt_token
            and self._api_key
            and (self._live_authenticated or not self._sandbox)
        )

    @staticmethod
    def _reply_error(res: Any) -> Optional[str]:
        """
        Error text if a SmartAPI reply is a failure, else None. Angel One answers either
        {status, message, errorcode, data} or, from its API gateway (e.g. expired token),
        {success: false, message, errorCode, data: ""}.
        """
        if not isinstance(res, dict):
            return "unexpected response"
        code = str(res.get("errorcode") or res.get("errorCode") or "").strip()
        if res.get("status") is False or res.get("success") is False or (code and code != "0"):
            return f"{res.get('message') or 'request failed'}{f' ({code})' if code else ''}"
        if "status" not in res and "success" not in res:
            return "unexpected response"
        return None

    @staticmethod
    def _resolve_symbol_token(order: BrokerOrderRequest) -> Optional[str]:
        if order.symbol_token:
            return str(order.symbol_token)
        try:
            from app.options.live_market_service import live_option_service

            inst = live_option_service.get_instrument_by_symbol(order.trading_symbol)
            if inst and inst.get("token"):
                return str(inst["token"])
        except Exception as exc:
            logger.warning("Symbol token lookup failed for %s: %s", order.trading_symbol, exc)
        return None

    @staticmethod
    def _fmt_price(value: Optional[Decimal]) -> str:
        if value is None:
            return "0"
        return str(Decimal(value).quantize(Decimal("0.05")))

    # placeOrder network handling. Attempts only repeat when the request provably never reached
    # Angel One (connect / TLS handshake / send failed), so a retry can never double an order.
    _PLACE_ATTEMPTS = 3
    _PLACE_TIMEOUT_SECONDS = 6.0
    _PLACE_RETRY_DELAY_SECONDS = 0.7
    _PLACE_LOOKUP_ATTEMPTS = 4
    _PLACE_LOOKUP_DELAY_SECONDS = 1.0

    @staticmethod
    def _order_book_time(row: dict[str, Any]) -> Optional[datetime]:
        from zoneinfo import ZoneInfo

        for key in ("updatetime", "exchorderupdatetime", "exchtime"):
            raw = str(row.get(key) or "").strip()
            if not raw:
                continue
            try:
                return datetime.strptime(raw, "%d-%b-%Y %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Kolkata"))
            except ValueError:
                continue
        return None

    def _find_recent_order(self, order: BrokerOrderRequest, tag: str, since: datetime) -> Optional[str]:
        """Order id of the order we just sent (same tag / symbol / side, placed after `since`), if Angel One
        has it; None when the order book was read and does not have it. Raises OrderOutcomeUnknown
        when the order book could not be read at all."""
        readable = False
        for attempt in range(self._PLACE_LOOKUP_ATTEMPTS):
            if attempt:
                time.sleep(self._PLACE_LOOKUP_DELAY_SECONDS)
            try:
                res = self.fetch_order_book()
            except Exception as exc:
                logger.warning("Order book lookup after lost placeOrder reply failed: %s", exc)
                continue
            if self._reply_error(res):
                continue
            readable = True
            for row in res.get("data") or []:
                if str(row.get("ordertag") or "") != tag:
                    continue
                if str(row.get("tradingsymbol") or "").upper() != order.trading_symbol.upper():
                    continue
                if str(row.get("transactiontype") or "").upper() != order.side.value:
                    continue
                placed_at = self._order_book_time(row)
                if placed_at is not None and placed_at < since - timedelta(seconds=5):
                    continue
                oid = str(row.get("orderid") or "").strip()
                if oid and oid not in self._orders:
                    self._remember_unique_id(row)
                    return oid
        if not readable:
            raise OrderOutcomeUnknown(
                f"Angel One did not confirm the order and its order book cannot be read (tag {tag}); "
                "the order may exist and is being checked."
            )
        return None

    def _submit_place_order(self, order: BrokerOrderRequest, payload: dict[str, Any]) -> dict[str, Any]:
        path = "/rest/secure/angelbroking/order/v1/placeOrder"
        tag = str(payload.get("ordertag") or "")
        since = datetime.now(timezone.utc)
        for attempt in range(1, self._PLACE_ATTEMPTS + 1):
            try:
                return self._smartapi_request(path, payload=payload, method="POST", timeout=self._PLACE_TIMEOUT_SECONDS)
            except urllib.error.HTTPError:
                raise  # Angel One answered: its reply decides, never resend.
            except urllib.error.URLError as exc:
                # urllib wraps only connect / TLS handshake / send failures in URLError:
                # Angel One never received this order, so sending it again is safe.
                if attempt < self._PLACE_ATTEMPTS:
                    logger.warning("Angel One placeOrder unreachable (%s); retry %s/%s",
                                   exc.reason, attempt + 1, self._PLACE_ATTEMPTS)
                    time.sleep(self._PLACE_RETRY_DELAY_SECONDS)
                    continue
                raise RuntimeError(
                    f"Angel One unreachable after {self._PLACE_ATTEMPTS} attempts ({exc.reason}); order NOT placed."
                ) from exc
            except (TimeoutError, ConnectionError, OSError) as exc:
                # The order was sent but the reply was lost: it may exist. Never resend; look it up.
                logger.error("Angel One placeOrder reply lost (%s); checking order book for tag %s", exc, tag)
                found = self._find_recent_order(order, tag, since) if tag else None
                if found:
                    logger.warning("Recovered order %s from order book after lost placeOrder reply", found)
                    return {"status": True, "message": "RECOVERED", "data": {"orderid": found}}
                raise RuntimeError(
                    f"Angel One did not answer placeOrder ({exc}) and the order is not in the order book; "
                    "order treated as NOT placed. Check the Angel One order book."
                ) from exc
        raise RuntimeError("Angel One placeOrder failed")  # pragma: no cover

    def _place_real_order(self, order: BrokerOrderRequest) -> BrokerOrderResponse:
        """POST /order/v1/placeOrder. Raises on any broker-side rejection of the request."""
        token = self._resolve_symbol_token(order)
        if not token:
            raise ValueError(f"Angel One symbol token not found for {order.trading_symbol}; order NOT placed.")
        if order.quantity <= 0:
            raise ValueError(f"Invalid order quantity {order.quantity} for {order.trading_symbol}")

        order_type = self._ORDER_TYPE_MAP.get(order.order_type.value, "MARKET")
        payload = {
            "variety": "STOPLOSS" if order_type.startswith("STOPLOSS") else "NORMAL",
            "tradingsymbol": order.trading_symbol,
            "symboltoken": token,
            "transactiontype": order.side.value,
            "exchange": order.exchange or "NFO",
            "ordertype": order_type,
            "producttype": self._PRODUCT_MAP.get(order.product_type.value, "INTRADAY"),
            "duration": "DAY",
            "price": "0" if order_type == "MARKET" else self._fmt_price(order.price),
            "triggerprice": self._fmt_price(order.trigger_price) if order.trigger_price else "0",
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(int(order.quantity)),
        }
        if order.client_order_id:
            payload["ordertag"] = order.client_order_id[:20]

        logger.warning(
            "ANGEL ONE LIVE ORDER -> %s %s x%s (%s, token=%s)",
            order.side.value, order.trading_symbol, order.quantity, order_type, token,
        )
        res = self._submit_place_order(order, payload)
        data = res.get("data") or {}
        order_id = str(data.get("orderid") or "").strip()
        if not res.get("status") or not order_id:
            err = self._reply_error(res) or (res.get("message") or "placeOrder failed")
            raise RuntimeError(f"Angel One rejected order request: {err}")

        response = BrokerOrderResponse(
            broker=BrokerType.ANGEL_ONE,
            order_id=order_id,
            client_order_id=str(data.get("uniqueorderid") or order.client_order_id or ""),
            trading_symbol=order.trading_symbol,
            side=order.side,
            order_status=OrderStatus.SUBMITTED,
            requested_quantity=order.quantity,
            filled_quantity=0,
            average_fill_price=None,
            status_message="Order accepted by Angel One",
            is_live=True,
        )
        self._orders[order_id] = response
        self._last_read.clear()  # replies from before this order are out of date
        self._remember_unique_id(data)
        return response

    def _remember_unique_id(self, row: dict[str, Any]) -> None:
        oid, unique = str(row.get("orderid") or "").strip(), str(row.get("uniqueorderid") or "").strip()
        if oid and unique:
            self._unique_order_ids[oid] = unique

    @staticmethod
    def _map_order_status(raw: str, filled: int, requested: int) -> OrderStatus:
        s = (raw or "").strip().lower()
        if s == "complete":
            return OrderStatus.FILLED
        if s == "rejected":
            return OrderStatus.REJECTED
        if s == "cancelled":
            return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.CANCELLED
        if filled > 0:
            return OrderStatus.FILLED if requested and filled >= requested else OrderStatus.PARTIALLY_FILLED
        return OrderStatus.SUBMITTED

    def _fetch_single_order(self, order_id: str) -> Optional[BrokerOrderResponse]:
        """One order through the individual order status API, or None when it cannot answer."""
        unique = self._unique_order_ids.get(str(order_id))
        if not unique:
            return None
        try:
            res = self._smartapi_request(f"/rest/secure/angelbroking/order/v1/details/{unique}", timeout=5.0)
        except Exception as exc:
            logger.info("Individual order status failed for %s (%s); reading the order book", order_id, exc)
            return None
        row = res.get("data") if isinstance(res, dict) else None
        if self._reply_error(res) or not isinstance(row, dict) or str(row.get("orderid") or "") != str(order_id):
            return None
        return self._order_from_row(row)

    def _order_from_row(self, row: dict[str, Any]) -> BrokerOrderResponse:
        order_id = str(row.get("orderid"))
        requested = int(float(row.get("quantity") or 0))
        filled = int(float(row.get("filledshares") or 0))
        avg_raw = row.get("averageprice")
        avg = Decimal(str(avg_raw)) if avg_raw not in (None, "", 0, "0") else None
        if avg is not None and avg <= 0:
            avg = None
        raw = str(row.get("orderstatus") or row.get("status") or "")
        resp = BrokerOrderResponse(
            broker=BrokerType.ANGEL_ONE,
            order_id=order_id,
            client_order_id=str(row.get("uniqueorderid") or ""),
            trading_symbol=str(row.get("tradingsymbol") or ""),
            side=OrderSide.SELL if str(row.get("transactiontype", "")).upper() == "SELL" else OrderSide.BUY,
            order_status=self._map_order_status(raw, filled, requested),
            requested_quantity=requested,
            filled_quantity=filled,
            average_fill_price=avg,
            status_message=str(row.get("text") or row.get("orderstatus") or ""),
            is_live=True,
            is_final=raw.strip().lower() in ("complete", "rejected", "cancelled"),
        )
        known = self._orders.get(order_id)
        if known is None or known.filled_quantity != filled:
            self._last_read.pop("getPosition", None)  # a new fill changed the position
        self._orders[order_id] = resp
        self._remember_unique_id(row)
        return resp

    def fetch_live_order_status(self, order_id: str) -> Optional[BrokerOrderResponse]:
        """The real order state from Angel One (single order, else the order book). None if unknown."""
        single = self._fetch_single_order(order_id)
        if single is not None:
            return single
        res = self.fetch_order_book()
        if self._reply_error(res):
            # Order book unreadable (e.g. session expired): status unknown, not "missing".
            logger.warning("Angel One order book unreadable for %s: %s", order_id, self._reply_error(res))
            return None
        for row in res.get("data") or []:
            if str(row.get("orderid")) == str(order_id):
                return self._order_from_row(row)
        return None

    def wait_for_order_final(
        self, order_id: str, timeout_seconds: float = 8.0, poll_seconds: float = 0.4
    ) -> Optional[BrokerOrderResponse]:
        """Poll the order book until the order is complete / rejected / cancelled or timeout."""
        deadline = time.monotonic() + timeout_seconds
        last: Optional[BrokerOrderResponse] = None
        while True:
            # The order book allows 1 request / second; asking faster only prolongs a refusal.
            gap = poll_seconds if str(order_id) in self._unique_order_ids else max(poll_seconds, 1.1)
            try:
                last = self.fetch_live_order_status(order_id) or last
            except Exception as exc:
                logger.warning("Order status poll failed for %s: %s", order_id, exc)
                gap = max(poll_seconds, 1.1)
            if last is not None and (last.is_final or last.order_status in (
                OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.CANCELLED
            )):
                return last
            if time.monotonic() >= deadline:
                return last
            time.sleep(min(gap, max(0.0, deadline - time.monotonic()) + 0.01))

    def cancel_live_order(self, order_id: str, variety: str = "NORMAL") -> bool:
        try:
            res = self._smartapi_request(
                "/rest/secure/angelbroking/order/v1/cancelOrder",
                payload={"variety": variety, "orderid": str(order_id)},
                method="POST",
            )
            return bool(res.get("status"))
        except Exception as exc:
            logger.error("Cancel order %s failed: %s", order_id, exc)
            return False

    def fetch_net_quantity(self, trading_symbol: str, exchange: str = "NFO", quick: bool = False) -> Optional[int]:
        """Net open quantity for `trading_symbol` in the demat (getPosition). None if unknown.
        quick: accept a reply up to one second old instead of waiting for the next allowed request."""
        res = self.recent_or_fetch("getPosition", self._READ_GAP_SECONDS) if quick else self.fetch_positions()
        err = self._reply_error(res)
        if err:
            # Never report 0 when the demat could not be read: the exit path would treat it as
            # "already flat" and skip the real SELL. None = unknown -> sell the algo quantity.
            logger.warning("Angel One positions unreadable for %s: %s", trading_symbol, err)
            return None
        total = 0
        for row in res.get("data") or []:
            if str(row.get("tradingsymbol", "")).upper() != trading_symbol.upper():
                continue
            if exchange and str(row.get("exchange", exchange)).upper() != exchange.upper():
                continue
            try:
                total += int(float(row.get("netqty") or 0))
            except (TypeError, ValueError):
                continue
        return total

    def place_order(self, order: BrokerOrderRequest, is_live: bool = False) -> BrokerOrderResponse:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")

        if is_live:
            if not self.can_place_real_orders:
                raise PermissionError("Angel One live session is not authenticated; real order NOT placed.")
            return self._place_real_order(order)

        order_id = f"AO_{uuid4().hex[:10].upper()}"
        fill_price = order.price or Decimal("125.50")

        # In PAPER mode or sandbox, generate simulated execution
        response = BrokerOrderResponse(
            broker=BrokerType.ANGEL_ONE,
            order_id=order_id,
            client_order_id=order.client_order_id or f"CLI_{uuid4().hex[:8]}",
            trading_symbol=order.trading_symbol,
            side=order.side,
            order_status=OrderStatus.FILLED if not is_live else OrderStatus.SUBMITTED,
            requested_quantity=order.quantity,
            filled_quantity=order.quantity if not is_live else 0,
            average_fill_price=fill_price if not is_live else None,
            status_message="Order placed via Angel One SmartAPI",
            is_live=is_live,
        )
        self._orders[order_id] = response

        if not is_live:
            trade_id = f"TR_{uuid4().hex[:8].upper()}"
            self._trades.append(
                BrokerTrade(
                    broker=BrokerType.ANGEL_ONE,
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
                avg = fill_price
                self._positions[order.trading_symbol] = BrokerPosition(
                    broker=BrokerType.ANGEL_ONE,
                    trading_symbol=order.trading_symbol,
                    exchange=order.exchange,
                    product_type=order.product_type.value,
                    quantity=qty,
                    buy_quantity=qty,
                    sell_quantity=0,
                    average_price=avg,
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
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Angel One order book")
        if updates.quantity:
            order.requested_quantity = updates.quantity
        order.status_message = "Order modified successfully"
        return order

    def cancel_order(self, order_id: str) -> BrokerOrderResponse:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Angel One order book")
        order.order_status = OrderStatus.CANCELLED
        order.status_message = "Order cancelled by user"
        return order

    def get_order_status(self, order_id: str) -> BrokerOrderResponse:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        order = self._orders.get(order_id)
        if not order:
            raise KeyError(f"Order {order_id} not found in Angel One order book")
        return order

    def get_trade_book(self) -> list[BrokerTrade]:
        if not self._connected:
            raise PermissionError("Angel One adapter is not authenticated")
        return self._trades

    def get_status(self, is_selected: bool = False) -> BrokerConnectionStatus:
        masked = None
        if self._client_code:
            masked = f"{self._client_code[:2]}***{self._client_code[-2:]}" if len(self._client_code) > 4 else self._client_code
        return BrokerConnectionStatus(
            broker=BrokerType.ANGEL_ONE,
            display_name=self.display_name,
            connected=self._connected,
            # The account is shown only while it is actually connected.
            account_id_masked=masked if self._connected else None,
            token_expiry=self._token_expiry.isoformat() if self._token_expiry else None,
            execution_mode="LIVE" if not self._sandbox and self._connected else "PAPER",
            live_trading_enabled=not self._sandbox and self._connected,
            is_selected_for_execution=is_selected,
            available_funds=str(self._funds.available_cash) if self._connected else None,
            used_margin=str(self._funds.used_margin) if self._connected else None,
            positions_count=len(self._positions),
            orders_count=len(self._orders),
            blockers=[] if self._connected else ["Angel One SmartAPI credentials (api_key, client_code, totp) not authenticated."],
            message="LOGIN EXPIRED AT MIDNIGHT · CONNECT ANGEL ONE AGAIN" if self._connected and self.session_expired else "CONNECTED (LIVE FEED AUTHENTICATED)" if self._connected and self._live_authenticated else "CONNECTED (PAPER READY)" if self._connected else "NOT CONNECTED · LIVE TRADING DISABLED",
            outbound_proxy=self.proxy_display if self._connected else None,
        )

    def export_session_state(self) -> dict[str, Any]:
        """Serialize persistent broker session credentials/tokens for DB storage."""
        return {
            "connected": self._connected,
            "sandbox": self._sandbox,
            "live_authenticated": self._live_authenticated,
            "api_key": self._api_key,
            "client_code": self._client_code,
            "client_name": self._client_name,
            "jwt_token": self._jwt_token,
            "refresh_token": self._refresh_token,
            "feed_token": self._feed_token,
            "token_expiry": self._token_expiry.isoformat() if self._token_expiry else None,
            "proxy": self._proxy,
        }

    def restore_session_state(self, state: dict[str, Any]) -> bool:
        """Restore persistent broker session across app logout/expiry or server restarts."""
        if not state or not state.get("connected"):
            return False
        self._api_key = state.get("api_key") or self._api_key
        self._client_code = state.get("client_code") or self._client_code
        self._client_name = state.get("client_name") or self._client_name
        self._jwt_token = state.get("jwt_token")
        self._refresh_token = state.get("refresh_token")
        self._feed_token = state.get("feed_token")
        self._live_authenticated = bool(state.get("live_authenticated", False))
        self.set_proxy(state.get("proxy") or None)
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
        if self._live_authenticated and self._token_expiry.tzinfo is not None \
                and self._token_expiry - datetime.now(timezone.utc) > timedelta(days=2):
            # Saved by an older version as "login time + 3650 days": show the real end of that login.
            self._token_expiry = session_end(self._token_expiry - timedelta(days=3650))
        self._connected = True
        return True
