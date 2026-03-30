"""
REST polling price source.

Polls Tradier GET /v1/markets/quotes at a configurable interval to provide
real-time price updates for active positions. Works on both sandbox and
production environments.
"""

import asyncio
import logging
from datetime import datetime

from guardian.price_source import PriceCallback, PriceUpdate

logger = logging.getLogger("guardian.price.rest")


class RestPriceSource:
    """REST polling backend for price monitoring.

    Batches all subscribed symbols into a single API call per poll cycle.
    """

    def __init__(self, tradier_client, poll_interval: float = 5.0):
        self._client = tradier_client
        self._poll_interval = poll_interval
        self._symbols: set[str] = set()
        self._callback: PriceCallback | None = None
        self._task: asyncio.Task | None = None
        self._running = False

    def set_callback(self, callback: PriceCallback) -> None:
        self._callback = callback

    def subscribe(self, symbols: set[str]) -> None:
        self._symbols |= symbols
        if symbols:
            logger.info("Subscribed to price updates: %s", symbols)

    def unsubscribe(self, symbols: set[str]) -> None:
        self._symbols -= symbols
        if symbols:
            logger.info("Unsubscribed from price updates: %s", symbols)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name="rest-price-poll")
        logger.info(
            "REST price source started (poll interval: %.1fs)", self._poll_interval
        )

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("REST price source stopped")

    async def _poll_loop(self) -> None:
        """Main polling loop — fetch quotes for all subscribed symbols."""
        while self._running:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Price poll error (will retry next cycle)")
            await asyncio.sleep(self._poll_interval)

    async def _poll_once(self) -> None:
        """Single poll cycle: fetch quotes and invoke callback."""
        if not self._symbols or not self._callback:
            return

        symbols_list = sorted(self._symbols)
        raw_quotes = await self._client.get_quotes(symbols_list)

        if not raw_quotes:
            return

        now = datetime.now()
        updates: dict[str, PriceUpdate] = {}
        for symbol, quote in raw_quotes.items():
            last = quote.get("last")
            if last is None:
                continue
            updates[symbol] = PriceUpdate(
                symbol=symbol,
                price=float(last),
                bid=quote.get("bid"),
                ask=quote.get("ask"),
                timestamp=now,
            )

        if updates:
            self._callback(updates)
