"""
Angel One SmartAPI WebSocket 2.0 Live Market Data Feed.

Provides real-time tick data for NIFTY and selected option instruments.
Ticks are dispatched to registered callbacks (e.g. strategy engine).

Protocol reference:
  wss://smartapisocket.angelone.in/smart-stream
  Auth via headers: Authorization, x-api-key, x-feed-token, x-client-code
  Subscribe: {"action": 1, "params": {"mode": 1, "tokenList": [{"exchangeType": 1, "tokens": ["26000"]}]}}
  Mode 1 = LTP only, Mode 3 = Full Snap Quote (LTP and the best 5 buyers / sellers)
  Options are subscribed in mode 3 (setting OPTION_FEED_MODE), the index in mode 1.

Exchange types:
  1 = NSE (for NIFTY index token 26000, also NSE equity options)
  2 = NFO (for NIFTY F&O derivative contracts)
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# NIFTY 50 index token on NSE
NIFTY_NSE_TOKEN = "26000"
NIFTY_EXCHANGE_TYPE = 1  # NSE

WS_URL = "wss://smartapisocket.angelone.in/smart-stream"

HEARTBEAT_SECONDS = 10.0            # Angel One closes a connection without a "ping" for 30 s
SILENCE_LIMIT_SECONDS = 25.0        # not even a "pong" for this long: the connection is dead
NO_TICK_LIMIT_SECONDS = 30.0        # prices were flowing, then none for this long in market hours
RECONNECT_FIRST_SECONDS = 1
RECONNECT_MAX_SECONDS = 5
RECONNECT_REFUSED_MAX_SECONDS = 60  # login refused (HTTP 401): only a new broker login helps

# Action codes
ACTION_SUBSCRIBE = 1
ACTION_UNSUBSCRIBE = 0

# Mode codes
MODE_LTP = 1
MODE_QUOTE = 2
MODE_FULL = 3

NFO_EXCHANGE_TYPE = 2


# (buyers, sellers) of a Snap Quote, best price first, each as (price in rupees, quantity).
Book = tuple[list[tuple[Decimal, int]], list[tuple[Decimal, int]]]


class LiveTick:
    """Single live tick received from Angel One WebSocket feed."""

    __slots__ = (
        "token", "exchange_type", "last_traded_price",
        "best_bid", "best_ask", "volume",
        "exchange_timestamp", "received_at", "book",
    )

    def __init__(
        self,
        token: str,
        exchange_type: int,
        last_traded_price: Decimal,
        best_bid: Optional[Decimal] = None,
        best_ask: Optional[Decimal] = None,
        volume: int = 0,
        exchange_timestamp: Optional[datetime] = None,
        book: Optional[Book] = None,
    ) -> None:
        # Kept apart from best_bid / best_ask, which decide paper fill prices.
        self.book = book
        self.token = token
        self.exchange_type = exchange_type
        self.last_traded_price = last_traded_price
        self.best_bid = best_bid
        self.best_ask = best_ask
        self.volume = volume
        self.exchange_timestamp = exchange_timestamp or datetime.now(timezone.utc)
        self.received_at = datetime.now(timezone.utc)

    def __repr__(self) -> str:
        return (
            f"<LiveTick token={self.token} ltp={self.last_traded_price} "
            f"at={self.exchange_timestamp.isoformat()}>"
        )


TickCallback = Callable[[LiveTick], None]


class AngelOneFeed:
    """
    Background thread that maintains a persistent Angel One WebSocket connection.

    Usage:
        feed = AngelOneFeed()
        feed.configure(jwt_token, feed_token, api_key, client_code)
        feed.subscribe("26000", exchange_type=1)
        feed.add_tick_callback(my_handler)
        feed.start()
        ...
        feed.stop()
    """

    def __init__(self) -> None:
        self._jwt_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._api_key: Optional[str] = None
        self._client_code: Optional[str] = None

        self._subscriptions: list[dict] = []
        self._ltp_only: set[str] = set()  # options that stayed silent in Snap Quote mode
        self._callbacks: list[TickCallback] = []

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # The open WebSocket while connected, so a token added later is subscribed at once
        # (not only on the next reconnect).
        self._ws = None

        self._last_message_at = 0.0   # monotonic time of the last message of any kind (ticks, pong)
        self._got_data = False        # this connection delivered something
        self._last_fresh_tick_at = 0.0  # monotonic time of the last tick with a current exchange time
        # True while the prices are random paper-simulation ticks; LIVE users never act on them.
        self.simulated = False

        # Feed state visible to callers
        self.connected = False
        self.last_error: Optional[str] = None
        self.last_tick_at: Optional[datetime] = None
        self.total_ticks_received = 0
        self.last_ltp: dict[str, Decimal] = {}
        # When each token's own last tick arrived (last_tick_at is the newest tick of ANY token).
        self.last_tick_at_by_token: dict[str, datetime] = {}

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def configure(
        self,
        jwt_token: str,
        feed_token: str,
        api_key: str,
        client_code: str,
    ) -> None:
        """Set Angel One credentials required for WebSocket auth."""
        self._jwt_token = jwt_token
        self._feed_token = feed_token
        self._api_key = api_key
        self._client_code = client_code
        logger.info("AngelOneFeed: credentials configured for client %s", client_code)

    def subscribe(self, token: str, exchange_type: int = NIFTY_EXCHANGE_TYPE, mode: int = MODE_LTP) -> None:
        """Add a token to the subscription list."""
        entry = {"exchangeType": exchange_type, "tokens": [token], "mode": mode}
        # Avoid duplicate subscriptions
        for existing in self._subscriptions:
            if existing["exchangeType"] == exchange_type and token in existing["tokens"]:
                return
        self._subscriptions.append(entry)
        logger.info("AngelOneFeed: queued subscription token=%s exchange=%d mode=%d", token, exchange_type, mode)

        # If already running, subscribe immediately
        if self._running and self._loop:
            asyncio.run_coroutine_threadsafe(self._send_subscribe([entry]), self._loop)

    def resubscribe(self, token: str, exchange_type: int = NIFTY_EXCHANGE_TYPE, mode: int = MODE_LTP) -> bool:
        """Send the subscription for `token` again even if it is already listed (a token that went
        silent). Returns True when the request was sent to a running feed. An option goes back to the
        plain LTP mode, in case Snap Quote is what does not arrive."""
        self._ltp_only.add(token)
        if not any(e["exchangeType"] == exchange_type and token in e["tokens"] for e in self._subscriptions):
            self._subscriptions.append({"exchangeType": exchange_type, "tokens": [token], "mode": mode})
        if self._running and self._loop:
            entry = {"exchangeType": exchange_type, "tokens": [token], "mode": mode}
            asyncio.run_coroutine_threadsafe(self._send_subscribe([entry]), self._loop)
            logger.warning("AngelOneFeed: re-sent subscription for silent token=%s", token)
            return True
        return False

    def call_in_feed_thread(self, fn: Callable[[], None]) -> bool:
        """Run `fn` between two ticks, on the thread that handles the ticks. False: feed not running."""
        loop = self._loop
        if not self._running or loop is None or not loop.is_running():
            return False
        try:
            loop.call_soon_threadsafe(fn)
        except RuntimeError:  # just closed
            return False
        return True

    def _wire_mode(self, exchange_type: int, token: str, mode: int) -> int:
        """The mode sent to Angel One: options with their buyers and sellers, unless switched off."""
        if mode != MODE_LTP or exchange_type != NFO_EXCHANGE_TYPE or token in self._ltp_only:
            return mode
        from app.core.config import get_settings

        return MODE_LTP if get_settings().option_feed_mode.strip().upper() == "LTP" else MODE_FULL

    def add_tick_callback(self, callback: TickCallback) -> None:
        """Register a callback that fires on every live tick."""
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def remove_tick_callback(self, callback: TickCallback) -> None:
        """Remove a previously registered callback."""
        self._callbacks = [c for c in self._callbacks if c is not callback]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> bool:
        """Start the feed in a background thread. Returns False if already running."""
        if self._running:
            logger.warning("AngelOneFeed: already running")
            return False
        if not self._jwt_token or not self._feed_token:
            logger.error("AngelOneFeed: cannot start — credentials not configured")
            self.last_error = "Credentials not configured. Call configure() first."
            return False
        self._running = True
        self.simulated = False
        self._thread = threading.Thread(target=self._run_event_loop, name="angel-one-feed", daemon=True)
        self._thread.start()
        logger.info("AngelOneFeed: background thread started")
        return True

    def start_paper_simulation(
        self,
        nifty_base: Decimal = Decimal("25856.85"),
        option_base: Decimal = Decimal("152.05"),
        option_token: str = "SIM_OPT",
    ) -> bool:
        """
        Starts a realistic real-time simulation thread for paper trading mode.
        Emits live ticks for NIFTY and the active option contract every 2s.
        """
        if self._running:
            return True
        self._running = True
        self.simulated = True
        self.connected = True
        self._thread = threading.Thread(
            target=self._run_paper_simulation,
            args=(nifty_base, option_base, option_token),
            name="angel-one-paper-sim",
            daemon=True,
        )
        self._thread.start()
        logger.info("AngelOneFeed: paper simulation tick thread started")
        return True

    def _run_paper_simulation(
        self,
        nifty_base: Decimal,
        option_base: Decimal,
        option_token: str,
    ) -> None:
        """Emits sub-second live ticks (~250ms) for NIFTY and all subscribed CE/PE options in paper mode."""
        import random
        cur_nifty = self.last_ltp.get(NIFTY_NSE_TOKEN) or nifty_base
        opt_prices: dict[str, Decimal] = {}
        vol_nifty = 2500000
        vol_opt = 350000

        while self._running:
            try:
                time.sleep(0.25)
                now_utc = datetime.now(timezone.utc)

                # NIFTY tick
                delta_nifty = Decimal(str(round(random.uniform(-2.5, 2.5), 2)))
                cur_nifty = (cur_nifty + delta_nifty).quantize(Decimal("0.05"))
                vol_nifty += random.randint(50, 400)
                nifty_tick = LiveTick(
                    token=NIFTY_NSE_TOKEN,
                    exchange_type=NIFTY_EXCHANGE_TYPE,
                    last_traded_price=cur_nifty,
                    best_bid=cur_nifty - Decimal("0.50"),
                    best_ask=cur_nifty + Decimal("0.50"),
                    volume=vol_nifty,
                    exchange_timestamp=now_utc,
                )
                self.last_ltp[NIFTY_NSE_TOKEN] = cur_nifty
                self.last_tick_at = now_utc
                self.total_ticks_received += 1
                for cb in list(self._callbacks):
                    try:
                        cb(nifty_tick)
                    except Exception:
                        pass

                # Subscribed NFO CE & PE option tokens (plus fallback option_token if none subscribed)
                opt_tokens = [
                    str(t)
                    for sub in list(self._subscriptions)
                    if sub.get("exchangeType") == 2
                    for t in sub.get("tokens", [])
                ]
                if not opt_tokens:
                    opt_tokens = [option_token]

                for tok in list(dict.fromkeys(opt_tokens)):
                    cur_opt = opt_prices.get(tok) or self.last_ltp.get(tok) or option_base
                    delta_opt = Decimal(str(round(random.uniform(-0.85, 0.85), 2)))
                    cur_opt = max(Decimal("5.00"), (cur_opt + delta_opt).quantize(Decimal("0.05")))
                    opt_prices[tok] = cur_opt
                    vol_opt += random.randint(10, 150)
                    opt_tick = LiveTick(
                        token=tok,
                        exchange_type=2,
                        last_traded_price=cur_opt,
                        best_bid=max(Decimal("0.05"), cur_opt - Decimal("0.10")),
                        best_ask=cur_opt + Decimal("0.10"),
                        volume=vol_opt,
                        exchange_timestamp=now_utc,
                    )
                    self.last_ltp[tok] = cur_opt
                    self.last_tick_at_by_token[tok] = now_utc
                    for cb in list(self._callbacks):
                        try:
                            cb(opt_tick)
                        except Exception:
                            pass

            except Exception as e:
                logger.warning("Paper sim error: %s", e)

    def stop(self) -> None:
        """Stop the feed gracefully."""
        self._running = False
        self.connected = False
        if self._loop and not self._loop.is_closed():
            def _cancel_loop_tasks() -> None:
                for task in asyncio.all_tasks(self._loop):
                    task.cancel()

            try:
                self._loop.call_soon_threadsafe(_cancel_loop_tasks)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        if self.simulated:
            # Random prices must never be mistaken for the market once the real feed starts.
            self.simulated = False
            self.last_ltp.clear()
            self.last_tick_at_by_token.clear()
            self.last_tick_at = None
        logger.info("AngelOneFeed: stopped")

    def reconnect(self) -> None:
        """Drop the open connection; the feed comes back within a second with the current credentials."""
        ws, loop = self._ws, self._loop
        if ws is not None and loop is not None and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(ws.close(), loop)

    def status_dict(self) -> dict:
        """Return a JSON-serializable status snapshot."""
        return {
            "connected": self.connected,
            "provider": "ANGEL_ONE",
            "last_error": self.last_error,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "total_ticks_received": self.total_ticks_received,
            "subscriptions": len(self._subscriptions),
            "last_ltp": {k: str(v) for k, v in self.last_ltp.items()},
        }

    # ------------------------------------------------------------------
    # Internal async loop (runs in background thread)
    # ------------------------------------------------------------------

    def _run_event_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect_loop())
        except asyncio.CancelledError:
            pass
        except Exception:
            if self._running:
                logger.exception("AngelOneFeed: event loop crashed")
        finally:
            self._loop.close()
            self.connected = False

    async def _connect_loop(self) -> None:
        """Reconnect loop. A connection that worked is reopened after a second; one that never
        worked backs off, up to 5 s (a refused login, HTTP 401, up to 60 s)."""
        import websockets  # local import to avoid import error at module load
        backoff = RECONNECT_FIRST_SECONDS

        while self._running:
            self._got_data = False
            limit = RECONNECT_MAX_SECONDS
            try:
                await self._connect_once(websockets)
                reason = "closed by Angel One"
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                if "401" in reason:
                    limit = RECONNECT_REFUSED_MAX_SECONDS
                self.last_error = self.last_error if "401" in reason else reason
            self.connected = False
            if not self._running:
                break
            if self._got_data:
                backoff = RECONNECT_FIRST_SECONDS
            logger.warning("AngelOneFeed: disconnected — %s. Reconnecting in %ds", reason, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, limit)

    async def _connect_once(self, websockets) -> None:
        raw_jwt = (self._jwt_token or "").strip()
        # Angel One SmartWebSocketV2 SDK passes raw jwtToken in Authorization.
        # However, some gateway revisions require "Bearer <jwtToken>".
        # We attempt with raw token, or toggle if 401 is encountered.
        if getattr(self, "_use_bearer_prefix", False):
            auth_val = f"Bearer {raw_jwt}" if not raw_jwt.startswith("Bearer ") else raw_jwt
        else:
            auth_val = raw_jwt[7:] if raw_jwt.startswith("Bearer ") else raw_jwt

        headers = {
            "Authorization": auth_val,
            "x-api-key": self._api_key or "",
            "x-feed-token": self._feed_token or "",
            "x-client-code": self._client_code or "",
        }
        ssl_context = ssl.create_default_context()
        logger.info("AngelOneFeed: connecting to %s for client %s", WS_URL, self._client_code)
        try:
            async with websockets.connect(
                WS_URL,
                additional_headers=headers,
                ssl=ssl_context,
                ping_interval=None,
                ping_timeout=None,
                close_timeout=2,
            ) as ws:
                self.connected = True
                self.last_error = None
                self._ws = ws
                self._last_message_at = time.monotonic()
                logger.info("AngelOneFeed: WebSocket connected successfully")

                # Subscribe to all queued tokens
                await self._send_subscribe(self._subscriptions, ws)

                reader = asyncio.ensure_future(self._read_messages(ws))
                heartbeat = asyncio.ensure_future(self._heartbeat(ws))
                try:
                    done, _pending = await asyncio.wait({reader, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()  # raises what ended the connection
                finally:
                    self._ws = None
                    for task in (reader, heartbeat):
                        task.cancel()
                    await asyncio.gather(reader, heartbeat, return_exceptions=True)
        except Exception as exc:
            # If rejected with 401, toggle between raw token and Bearer for next attempt
            if "401" in str(exc):
                self._use_bearer_prefix = not getattr(self, "_use_bearer_prefix", False)
                self.last_error = "Angel One rejected WebSocket (HTTP 401). Token may be simulated or expired. Please re-authenticate with valid PIN & TOTP."
            raise

        self.connected = False
        logger.info("AngelOneFeed: WebSocket disconnected")

    async def _read_messages(self, ws) -> None:
        async for raw_message in ws:
            if not self._running:
                break
            self._last_message_at = time.monotonic()
            self._got_data = True
            if raw_message in ("pong", b"pong"):
                continue
            self._handle_raw_message(raw_message)

    async def _heartbeat(self, ws) -> None:
        """Angel One needs a "ping" text at least every 30 s and answers "pong". A connection that
        stays silent, or sends pongs but no price during market hours, is dropped and reopened."""
        opened = time.monotonic()
        while self._running:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            now = time.monotonic()
            if now - self._last_message_at > SILENCE_LIMIT_SECONDS:
                raise ConnectionError(f"no data from Angel One for {now - self._last_message_at:.0f}s")
            # Only when prices were flowing minutes ago (never on a holiday, when none come at all).
            quiet = now - self._last_fresh_tick_at
            if self._last_fresh_tick_at and now - opened > NO_TICK_LIMIT_SECONDS < quiet < 900 and self._market_open():
                raise ConnectionError(f"no price from Angel One for {quiet:.0f}s in market hours")
            await ws.send("ping")

    @staticmethod
    def _market_open() -> bool:
        from app.market_data.routes import _in_market_session

        return _in_market_session(datetime.now(timezone.utc))

    async def _send_subscribe(self, subscriptions: list[dict], ws=None) -> None:
        if not subscriptions:
            return
        subscriptions = [
            {"exchangeType": sub["exchangeType"], "tokens": [t],
             "mode": self._wire_mode(sub["exchangeType"], t, sub.get("mode", MODE_LTP))}
            for sub in subscriptions for t in sub["tokens"]
        ]
        # Group by mode
        by_mode: dict[int, list[dict]] = {}
        for sub in subscriptions:
            mode = sub.get("mode", MODE_LTP)
            by_mode.setdefault(mode, [])
            # Group tokens by exchangeType within mode
            merged = False
            for entry in by_mode[mode]:
                if entry["exchangeType"] == sub["exchangeType"]:
                    for t in sub["tokens"]:
                        if t not in entry["tokens"]:
                            entry["tokens"].append(t)
                    merged = True
                    break
            if not merged:
                by_mode[mode].append({"exchangeType": sub["exchangeType"], "tokens": list(sub["tokens"])})

        for mode, token_list in by_mode.items():
            msg = json.dumps({
                "action": ACTION_SUBSCRIBE,
                "params": {"mode": mode, "tokenList": token_list},
            })
            target = ws or self._ws
            if target is not None:
                try:
                    await target.send(msg)
                    logger.info("AngelOneFeed: subscribed mode=%d tokens=%s", mode, token_list)
                except Exception as exc:
                    # Connection dropping: the token is in the list and goes out on reconnect.
                    logger.warning("AngelOneFeed: subscribe send failed (%s); will retry on reconnect", exc)
            else:
                # Will be sent on next connect
                logger.info("AngelOneFeed: subscription queued (not yet connected)")

    def _handle_raw_message(self, raw: str | bytes) -> None:
        """Parse incoming WebSocket message and dispatch ticks."""
        try:
            if isinstance(raw, bytes):
                # Angel One WebSocket 2.0 may send binary or JSON
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    # Binary format: parse as per SmartAPI binary protocol
                    data = self._parse_binary_tick(raw)
                    if data is None:
                        return
            else:
                data = json.loads(raw)

            tick = self._parse_tick(data)
            if tick is None:
                return

            self.last_tick_at = tick.received_at
            if abs((tick.received_at - tick.exchange_timestamp).total_seconds()) < 60:
                self._last_fresh_tick_at = time.monotonic()
            self.total_ticks_received += 1
            self.last_ltp[tick.token] = tick.last_traded_price
            self.last_tick_at_by_token[tick.token] = tick.received_at

            for cb in self._callbacks:
                try:
                    cb(tick)
                except Exception:
                    logger.exception("AngelOneFeed: tick callback raised exception")

        except Exception:
            logger.exception("AngelOneFeed: failed to handle message")

    def _parse_tick(self, data: dict) -> Optional[LiveTick]:
        """Parse a JSON tick message from Angel One WebSocket 2.0."""
        # JSON format from Angel One SmartAPI WebSocket
        # {"token":"26000","exchange_type":1,"last_traded_price":2456600,"exchange_timestamp":...}
        if not isinstance(data, dict):
            return None

        token = str(data.get("token", data.get("tk", "")))
        if not token:
            return None

        # LTP is in paise (multiply by 0.01 to get rupees) OR already in rupees
        raw_ltp = data.get("last_traded_price", data.get("ltp", data.get("lp", 0)))
        raw_dec = Decimal(str(raw_ltp or 0))
        if data.get("_in_paise"):
            ltp_rupees = raw_dec / Decimal("100")
        elif raw_dec > Decimal("100000") and token == "26000":
            ltp_rupees = raw_dec / Decimal("100")
        elif raw_dec > Decimal("5000") and token != "26000":
            ltp_rupees = raw_dec / Decimal("100")
        else:
            ltp_rupees = raw_dec

        exchange_type = int(data.get("exchange_type", data.get("exchange_feed_type", NIFTY_EXCHANGE_TYPE)))

        # Optional fields
        raw_bid = data.get("best_bid_price", data.get("bp1", None))
        raw_ask = data.get("best_offer_price", data.get("sp1", None))
        volume = int(data.get("volume_trade_for_the_day", data.get("v", 0)) or 0)

        best_bid = Decimal(str(raw_bid)) / Decimal("100") if raw_bid else None
        best_ask = Decimal(str(raw_ask)) / Decimal("100") if raw_ask else None

        # Timestamp (always normalize to UTC-aware)
        raw_ts = data.get("exchange_timestamp", data.get("ft", None))
        if raw_ts:
            try:
                if isinstance(raw_ts, (int, float)):
                    ex_ts = datetime.fromtimestamp(raw_ts / 1000.0, tz=timezone.utc)
                else:
                    ex_ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                    if ex_ts.tzinfo is None:
                        ex_ts = ex_ts.replace(tzinfo=timezone.utc)
            except Exception:
                ex_ts = datetime.now(timezone.utc)
        else:
            ex_ts = datetime.now(timezone.utc)

        return LiveTick(
            token=token,
            exchange_type=exchange_type,
            last_traded_price=ltp_rupees,
            best_bid=best_bid,
            best_ask=best_ask,
            volume=volume,
            exchange_timestamp=ex_ts,
            book=data.get("_book"),
        )

    @staticmethod
    def _parse_book(raw: bytes) -> Optional[Book]:
        """Best 5 buyers and sellers of a Snap Quote packet: ten 20-byte entries from byte 147, each
        flag (1 = buyer), quantity, price in paise, number of orders. None when it makes no sense."""
        if len(raw) < 347 or raw[0] != MODE_FULL:
            return None
        import struct

        buyers: list[tuple[Decimal, int]] = []
        sellers: list[tuple[Decimal, int]] = []
        for at in range(147, 347, 20):
            flag, quantity, paise, _orders = struct.unpack_from("<HqqH", raw, at)
            if quantity > 0 and paise > 0:
                (buyers if flag == 1 else sellers).append((Decimal(paise) / 100, quantity))
        buyers.sort(reverse=True)
        sellers.sort()
        if buyers and sellers and buyers[0][0] >= sellers[0][0]:
            return None
        return (buyers, sellers) if buyers or sellers else None

    def _parse_binary_tick(self, raw: bytes) -> Optional[dict]:
        """
        Parse Angel One SmartStream WebSocket 2.0 binary packet.
        Supports both official SmartStream format and custom framed binary streams.
        """
        try:
            if len(raw) < 39:
                return None
            import struct as _struct

            token = ""
            exchange_type = 1
            ltp_paise = 0
            ex_ts_ms = 0

            # 1. Try SmartStream V2 official format: [0: exchange, 1..26: token, 26: mode, 27..35: timestamp, 35..43: ltp]
            cand_token = raw[1:26].split(b"\x00")[0].decode("utf-8", errors="ignore").strip()
            if cand_token.isalnum():
                token = cand_token
                exchange_type = raw[0]
                for endian in ("<", ">"):
                    ts = _struct.unpack(f"{endian}q", raw[27:35])[0]
                    if len(raw) >= 43:
                        ltp = _struct.unpack(f"{endian}q", raw[35:43])[0]
                    else:
                        ltp = _struct.unpack(f"{endian}I", raw[35:39])[0]
                    if 0 < ltp < 100_000_000_000:
                        ex_ts_ms = ts
                        ltp_paise = ltp
                        break

            # 2. Try framed / header-padded binary packets (e.g. 51-byte packet with seq + ts + ltp)
            if not token or ltp_paise == 0:
                for t_start in (2, 3, 0):
                    cand = raw[t_start:t_start + 25].split(b"\x00")[0].decode("utf-8", errors="ignore").strip()
                    if cand.isalnum():
                        token = cand
                        exchange_type = raw[1] if t_start > 0 else 1
                        rem = raw[t_start + 25:]
                        if len(rem) >= 24:  # 3x 8-byte ints (seq, ts, ltp)
                            for endian in (">", "<"):
                                ltp = _struct.unpack(f"{endian}q", rem[16:24])[0]
                                if 0 < ltp < 100_000_000_000:
                                    ex_ts_ms = _struct.unpack(f"{endian}q", rem[8:16])[0]
                                    ltp_paise = ltp
                                    break
                        elif len(rem) >= 16:  # 2x 8-byte ints (ts, ltp)
                            for endian in (">", "<"):
                                ltp = _struct.unpack(f"{endian}q", rem[8:16])[0]
                                if 0 < ltp < 100_000_000_000:
                                    ex_ts_ms = _struct.unpack(f"{endian}q", rem[0:8])[0]
                                    ltp_paise = ltp
                                    break
                        if token and ltp_paise > 0:
                            break

            if not token or ltp_paise == 0:
                return None

            return {
                "token": token,
                "exchange_type": exchange_type,
                "last_traded_price": ltp_paise,
                "exchange_timestamp": ex_ts_ms,
                "_in_paise": True,
                "_book": self._parse_book(raw),
            }
        except Exception:
            logger.debug("AngelOneFeed: failed to parse binary tick (len=%d)", len(raw))
            return None


# ---------------------------------------------------------------------------
# Module-level singleton — shared across the application
# ---------------------------------------------------------------------------

angel_one_feed = AngelOneFeed()
