import asyncio
import logging
from collections import defaultdict

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class CandleStream:
    def __init__(self) -> None:
        self._subscribers: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    async def subscribe(self, instrument_id: str, websocket: WebSocket) -> None:
        self._loop = asyncio.get_running_loop()
        async with self._lock:
            self._subscribers[instrument_id].add(websocket)

    async def unsubscribe(self, instrument_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            subscribers = self._subscribers.get(instrument_id)
            if subscribers:
                subscribers.discard(websocket)
                if not subscribers:
                    self._subscribers.pop(instrument_id, None)

    async def publish(self, instrument_id: str, message: dict[str, object]) -> None:
        async with self._lock:
            subscribers = list(self._subscribers.get(instrument_id, set()))
        disconnected: list[WebSocket] = []
        for websocket in subscribers:
            try:
                await websocket.send_json(message)
            except Exception:
                logger.debug("Dropping disconnected candle subscriber", exc_info=True)
                disconnected.append(websocket)
        for websocket in disconnected:
            await self.unsubscribe(instrument_id, websocket)


candle_stream = CandleStream()
