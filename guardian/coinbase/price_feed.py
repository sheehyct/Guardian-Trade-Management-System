"""
Price feed for Coinbase FCM futures positions.

Polls product ticker data at a configurable interval and delivers price
updates to a callback. Manages per-product subscriptions.

Phase 3 implements REST polling. WebSocket streaming can be added as
an alternative backend behind the same callback interface.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from guardian.coinbase.client import CoinbaseAPIError, CoinbaseClient

logger = logging.getLogger("guardian.coinbase.price_feed")


@dataclass
class FuturesPriceUpdate:
    """A single price observation for a futures product.

    Tracks bid, ask, and last trade price separately. The bid is the
    executable sell price (relevant for LONG stop evaluation) and ask is
    the executable buy price (relevant for SHORT stop evaluation).
    """

    product_id: str
    price: float  # best available price (last trade, or mid if unavailable)
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    timestamp: datetime = field(default_factory=datetime.now)


# Callback type: receives a dict of product_id -> FuturesPriceUpdate
FuturesPriceCallback = Callable[[dict[str, FuturesPriceUpdate]], None]


class CoinbasePriceFeed:
    """REST polling price feed for Coinbase futures.

    Polls each subscribed product via the SDK and invokes a callback with
    price updates. Products are polled in parallel using asyncio.gather.
    """

    def __init__(self, client: CoinbaseClient, poll_interval: float = 1.0):
        self._client = client
        self._poll_interval = poll_interval
        self._subscriptions: set[str] = set()
        self._callback: FuturesPriceCallback | None = None
        self._task: asyncio.Task | None = None
        self._running = False

    def set_callback(self, callback: FuturesPriceCallback) -> None:
        """Register the function to call when new prices arrive."""
        self._callback = callback

    def subscribe(self, product_ids: set[str]) -> None:
        """Add products to the watch list."""
        self._subscriptions |= product_ids
        if product_ids:
            logger.info("Price feed subscribed: %s", product_ids)

    def unsubscribe(self, product_ids: set[str]) -> None:
        """Remove products from the watch list."""
        self._subscriptions -= product_ids
        if product_ids:
            logger.info("Price feed unsubscribed: %s", product_ids)

    async def start(self) -> None:
        """Start the polling loop."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name="coinbase-price-poll")
        logger.info(
            "Coinbase price feed started (poll interval: %.1fs)", self._poll_interval
        )

    async def stop(self) -> None:
        """Stop the polling loop and release resources."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("Coinbase price feed stopped")

    async def _poll_loop(self) -> None:
        """Main polling loop -- fetch prices for all subscribed products."""
        while self._running:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Price poll error (will retry next cycle)")
            await asyncio.sleep(self._poll_interval)

    async def _poll_once(self) -> None:
        """Single poll cycle: fetch prices and invoke callback."""
        if not self._subscriptions or not self._callback:
            return

        products = sorted(self._subscriptions)
        tasks = [self._fetch_price(pid) for pid in products]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        now = datetime.now()
        updates: dict[str, FuturesPriceUpdate] = {}

        for product_id, result in zip(products, results):
            if isinstance(result, Exception):
                logger.warning("Price fetch failed for %s: %s", product_id, result)
                continue
            if result is not None:
                updates[product_id] = FuturesPriceUpdate(
                    product_id=product_id,
                    price=result["price"],
                    bid=result.get("bid"),
                    ask=result.get("ask"),
                    last=result.get("last"),
                    timestamp=now,
                )

        if updates:
            self._callback(updates)

    async def _fetch_price(self, product_id: str) -> dict | None:
        """Fetch bid, ask, and last trade price for a single product.

        Uses the product_book endpoint which returns real bid/ask data
        for FCM futures (the product endpoint returns empty strings).
        """
        try:
            book = await self._client.get_product_book(product_id, limit=1)
            if not book:
                return None

            result: dict[str, float | None] = {"bid": None, "ask": None, "last": None}

            # Extract bid/ask from order book
            pricebook = book.get("pricebook", {})
            bids = pricebook.get("bids", [])
            asks = pricebook.get("asks", [])

            if bids and isinstance(bids, list):
                bid_entry = bids[0]
                bid_raw = bid_entry.get("price") if isinstance(bid_entry, dict) else None
                if bid_raw and str(bid_raw).strip():
                    result["bid"] = float(str(bid_raw))

            if asks and isinstance(asks, list):
                ask_entry = asks[0]
                ask_raw = ask_entry.get("price") if isinstance(ask_entry, dict) else None
                if ask_raw and str(ask_raw).strip():
                    result["ask"] = float(str(ask_raw))

            # Last trade price from book response
            last_raw = book.get("last")
            if last_raw and str(last_raw).strip():
                result["last"] = float(str(last_raw))

            # Best available: last > mid(bid,ask) > bid > ask
            if result["last"] is not None:
                result["price"] = result["last"]
            elif result["bid"] is not None and result["ask"] is not None:
                result["price"] = (result["bid"] + result["ask"]) / 2
            elif result["bid"] is not None:
                result["price"] = result["bid"]
            elif result["ask"] is not None:
                result["price"] = result["ask"]
            else:
                return None

            return result
        except CoinbaseAPIError:
            logger.debug("API error fetching price for %s", product_id)
            return None
        except (ValueError, TypeError) as exc:
            logger.debug("Price parse error for %s: %s", product_id, exc)
            return None
