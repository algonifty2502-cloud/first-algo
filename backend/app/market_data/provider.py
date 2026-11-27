import asyncio
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from collections.abc import Awaitable, Callable
from typing import Protocol

from app.market_data.schemas import Candle


PublishCandle = Callable[[str, Candle], Awaitable[None]]


class MarketDataProvider(Protocol):
    """Interface implemented by simulated and future broker data sources."""

    def is_running(self, instrument_id: str) -> bool: ...

    def start(
        self, instrument_id: str, initial_price: Decimal, interval_seconds: int, publish: PublishCandle
    ) -> bool: ...

    async def stop(self, instrument_id: str) -> bool: ...


class SimulatedMarketDataProvider:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._initial_prices: dict[str, Decimal] = {}

    def is_running(self, instrument_id: str) -> bool:
        task = self._tasks.get(instrument_id)
        return task is not None and not task.done()

    def start(
        self, instrument_id: str, initial_price: Decimal, interval_seconds: int, publish: PublishCandle
    ) -> bool:
        if self.is_running(instrument_id):
            return False
        self._initial_prices[instrument_id] = initial_price
        task = asyncio.create_task(self._produce(instrument_id, initial_price, interval_seconds, publish))
        self._tasks[instrument_id] = task
        return True

    async def stop(self, instrument_id: str) -> bool:
        task = self._tasks.pop(instrument_id, None)
        self._initial_prices.pop(instrument_id, None)
        if task is None:
            return False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return True

    async def stop_all(self) -> None:
        for instrument_id in list(self._tasks):
            await self.stop(instrument_id)

    async def _produce(self, instrument_id: str, initial_price: Decimal, interval_seconds: int, publish) -> None:
        rng = random.Random()
        price = initial_price
        timestamp = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        while True:
            await asyncio.sleep(interval_seconds)
            open_price = price
            close_price = max(Decimal("0.0001"), open_price * Decimal(str(1 + rng.uniform(-0.002, 0.002))))
            wick = open_price * Decimal(str(rng.uniform(0.0001, 0.001)))
            candle = Candle(
                timestamp=timestamp,
                open=open_price.quantize(Decimal("0.0001")),
                high=(max(open_price, close_price) + wick).quantize(Decimal("0.0001")),
                low=max(Decimal("0.0001"), min(open_price, close_price) - wick).quantize(Decimal("0.0001")),
                close=close_price.quantize(Decimal("0.0001")),
                volume=rng.randint(1, 1000),
            )
            await publish(instrument_id, candle)
            price = candle.close
            timestamp += timedelta(minutes=1)


simulated_provider = SimulatedMarketDataProvider()
