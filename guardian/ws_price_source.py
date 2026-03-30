"""
WebSocket streaming price source (production only).

Streams real-time market data from Tradier's WebSocket endpoint.
Requires production API with scope-stream enabled.
Falls back to REST polling if connection fails.
"""

import asyncio
import json
import logging
from datetime import datetime

import websockets

from guardian.price_source import PriceCallback, PriceUpdate

logger = logging.getLogger("guardian.price.ws")

_INITIAL_BACKOFF = 2
_MAX_BACKOFF = 30
_KEEPALIVE_TIMEOUT = 90  # seconds -- Tradier sessions expire after 5 min idle


class WebSocketPriceSource:
    """WebSocket streaming backend for price monitoring.

    Connects to Tradier market events stream and pushes real-time
    price updates via callback. Production environment only.
    """

    def __init__(self, tradier_client, ws_url: str):
        self._client = tradier_client
        self._ws_url = ws_url
        self._symbols: set[str] = set()
        self._callback: PriceCallback | None = None
        self._task: asyncio.Task | None = None
        self._ws = None
        self._running = False

    def set_callback(self, callback: PriceCallback) -> None:
        self._callback = callback

    def subscribe(self, symbols: set[str]) -> None:
        self._symbols |= symbols
        if symbols:
            logger.info("WS subscribed: %s", symbols)

    def unsubscribe(self, symbols: set[str]) -> None:
        self._symbols -= symbols
        if symbols:
            logger.info("WS unsubscribed: %s", symbols)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(
            self._connect_loop(), name="ws-price-stream"
        )
        logger.info("WebSocket price source started")

    async def stop(self) -> None:
        self._running = False
        if self._ws:
            await self._ws.close()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("WebSocket price source stopped")

    async def _reconnect_delay(self, seconds: float) -> None:
        """Sleep before reconnection. Separate method for testability."""
        await asyncio.sleep(seconds)

    async def _connect_loop(self) -> None:
        """Main connection loop with exponential backoff reconnection."""
        backoff = _INITIAL_BACKOFF

        while self._running:
            try:
                session_id = await self._client.create_market_session()
                uri = f"{self._ws_url}/v1/markets/events"

                async with websockets.connect(uri) as ws:
                    self._ws = ws
                    # Subscribe to trade events for all tracked symbols
                    symbols_list = sorted(self._symbols)
                    if not symbols_list:
                        # No symbols to stream — wait and retry
                        await asyncio.sleep(1)
                        continue

                    payload = json.dumps({
                        "symbols": symbols_list,
                        "sessionid": session_id,
                        "filter": ["trade"],
                    })
                    await ws.send(payload)
                    logger.info(
                        "WS connected, streaming %d symbols", len(symbols_list)
                    )
                    backoff = _INITIAL_BACKOFF

                    while True:
                        try:
                            message = await asyncio.wait_for(
                                ws.recv(), timeout=_KEEPALIVE_TIMEOUT
                            )
                        except asyncio.TimeoutError:
                            try:
                                pong = await ws.ping()
                                await asyncio.wait_for(pong, timeout=10)
                                logger.debug("WS price keepalive ping/pong OK")
                            except Exception:
                                logger.warning(
                                    "WS price keepalive failed -- reconnecting"
                                )
                                break
                            continue
                        try:
                            event = json.loads(message)
                        except (json.JSONDecodeError, TypeError):
                            logger.warning("Malformed WS message: %s", message)
                            continue
                        self._handle_message(event)

            except asyncio.CancelledError:
                break

            except websockets.ConnectionClosed:
                if not self._running:
                    break
                logger.warning(
                    "WS price stream disconnected, reconnecting in %ds...",
                    backoff,
                )
                await self._reconnect_delay(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF)

            except Exception:
                if not self._running:
                    break
                logger.exception(
                    "WS price stream error, reconnecting in %ds...", backoff
                )
                await self._reconnect_delay(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF)

    def _handle_message(self, event: dict) -> None:
        """Process a single market event message."""
        if not self._callback:
            return

        event_type = event.get("type")
        if event_type != "trade":
            return

        symbol = event.get("symbol")
        price = event.get("price")
        if not symbol or price is None:
            return

        # Only process symbols we're tracking
        if symbol not in self._symbols:
            return

        update = PriceUpdate(
            symbol=symbol,
            price=float(price),
            bid=event.get("bid"),
            ask=event.get("ask"),
            timestamp=datetime.now(),
        )
        self._callback({symbol: update})
