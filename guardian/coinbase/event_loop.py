"""
Coinbase GUARDIAN orchestrator (event loop).

Wires together the price feed, ratchet manager, position detector, and
position tracker into a cohesive monitoring loop. Manages:
  - Price feed subscription lifecycle (subscribe/unsubscribe per position)
  - Periodic position detection (discover new / detect closes)
  - Periodic order health checks (verify TP/SL orders still active)
  - Price callback -> ratchet evaluation pipeline
  - Graceful shutdown
"""

import asyncio
import logging

from guardian.coinbase.config import CoinbaseGuardianConfig
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.price_feed import CoinbasePriceFeed, FuturesPriceUpdate
from guardian.coinbase.ratchet_manager import RatchetManager

logger = logging.getLogger("guardian.coinbase.loop")


class CoinbaseEventLoop:
    """Main orchestrator for the Coinbase GUARDIAN system.

    Coordinates all components and manages the async lifecycle.
    """

    def __init__(
        self,
        config: CoinbaseGuardianConfig,
        price_feed: CoinbasePriceFeed,
        ratchet_manager: RatchetManager,
        position_detector: PositionDetector,
        tracker: CoinbasePositionTracker,
        health_check=None,
        on_new_product=None,
        skip_set: set[str] | None = None,
    ):
        self._config = config
        self._feed = price_feed
        self._ratchet = ratchet_manager
        self._detector = position_detector
        self._tracker = tracker
        self._health = health_check
        # Optional async callable invoked with a single product_id whenever a
        # new position is adopted. Used by run_coinbase_guardian.py to extend
        # the tick logger's WS subscription at runtime. Failures are logged
        # but must never abort the main event loop.
        self._on_new_product = on_new_product
        # S1a (GUARDIAN-33): product_ids the operator told the startup menu
        # to skip this session. Passed to detect_positions on every scan so
        # the periodic loop does not re-adopt a position the operator chose
        # to leave alone. Empty set (not None) keeps membership checks cheap.
        self._skip_set: set[str] = set(skip_set) if skip_set else set()
        self._running = False
        self._shutdown_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

        # Wire the price callback
        self._feed.set_callback(self._on_prices)

    async def start(self) -> None:
        """Start all components and background loops."""
        if self._running:
            return
        self._running = True
        self._shutdown_event.clear()

        # Initial position detection
        logger.info("Running initial position detection...")
        new_brackets = await self._detector.detect_positions(skip_products=self._skip_set)
        for bracket in new_brackets:
            self._feed.subscribe({bracket.product_id})
            await self._notify_new_product(bracket.product_id)
            logger.info(
                "Monitoring %s %s @ %.4f", bracket.product_id, bracket.side, bracket.entry_price
            )

        # Subscribe to any positions already in the tracker (crash recovery)
        for bracket in self._tracker.get_active_positions():
            self._feed.subscribe({bracket.product_id})
            await self._notify_new_product(bracket.product_id)

        # Start price feed
        await self._feed.start()

        # Start background loops
        self._tasks = [
            asyncio.create_task(
                self._position_scan_loop(),
                name="coinbase-position-scan",
            ),
            asyncio.create_task(
                self._order_health_loop(),
                name="coinbase-order-health",
            ),
        ]

        # Start heartbeat loop if health check is available
        if self._health:
            self._tasks.append(
                asyncio.create_task(
                    self._heartbeat_loop(),
                    name="coinbase-heartbeat",
                )
            )
            try:
                self._health.update(
                    status="running",
                    active_positions=len(self._tracker.get_active_positions()),
                )
            except OSError:
                logger.exception("Health file startup update failed")

        logger.info(
            "Coinbase GUARDIAN event loop started (position scan: %.0fs, order health: %.0fs)",
            self._config.position_poll_interval,
            self._config.order_check_interval,
        )

    async def stop(self) -> None:
        """Graceful shutdown: stop all loops and components."""
        if not self._running:
            return
        self._running = False
        self._shutdown_event.set()

        # Cancel background tasks
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        # Stop components
        await self._feed.stop()
        await self._ratchet.shutdown()

        if self._health:
            try:
                self._health.update(status="stopped")
            except OSError:
                logger.exception("Health file shutdown update failed")

        logger.info("Coinbase GUARDIAN event loop stopped")

    async def run_until_shutdown(self) -> None:
        """Run the event loop until shutdown is signaled."""
        await self.start()
        try:
            await self._shutdown_event.wait()
        finally:
            await self.stop()

    def request_shutdown(self) -> None:
        """Signal the event loop to shut down."""
        logger.info("Shutdown requested")
        self._shutdown_event.set()

    # --- Price callback ---

    def _on_prices(self, updates: dict[str, FuturesPriceUpdate]) -> None:
        """Callback from price feed: update brackets and evaluate ratchets.

        This runs synchronously in the event loop thread. Ratchet
        evaluations dispatch async work via create_task internally.
        """
        changed = False

        for product_id, update in updates.items():
            bracket = self._tracker.get_position(product_id)
            if bracket is None or bracket.status == "closed":
                continue

            try:
                bracket.current_price = update.price
                bracket.current_bid = update.bid
                bracket.current_ask = update.ask
                bracket.last_price_update = update.timestamp
                changed = True

                # Ratchet evaluation (updates MFE/MAE, checks soft stops)
                self._ratchet.evaluate(bracket)
            except Exception:
                logger.exception(
                    "Error processing price update for %s (price=%.4f)",
                    product_id,
                    update.price,
                )

        if changed:
            try:
                self._tracker.persist()
            except Exception:
                logger.exception("Failed to persist state after price update")

    # --- Background loops ---

    async def _position_scan_loop(self) -> None:
        """Periodically scan for new positions and offline closes."""
        while self._running:
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=self._config.position_poll_interval,
                )
                break  # Shutdown signaled
            except asyncio.TimeoutError:
                pass

            try:
                new_brackets = await self._detector.detect_positions(skip_products=self._skip_set)
                for bracket in new_brackets:
                    self._feed.subscribe({bracket.product_id})
                    await self._notify_new_product(bracket.product_id)
                    logger.info(
                        "New position detected: %s %s @ %.4f",
                        bracket.product_id,
                        bracket.side,
                        bracket.entry_price,
                    )

                # Unsubscribe closed positions from price feed
                self._drain_closed_subscriptions()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Position scan error (will retry next cycle)")

    async def _order_health_loop(self) -> None:
        """Periodically verify TP/SL order health."""
        while self._running:
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=self._config.order_check_interval,
                )
                break
            except asyncio.TimeoutError:
                pass

            try:
                await self._detector.check_order_health()
                self._drain_closed_subscriptions()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Order health check error (will retry next cycle)")

    async def _notify_new_product(self, product_id: str) -> None:
        """Invoke the on_new_product callback, swallowing any exception.

        The tick logger's WS subscribe call is best-effort: if it fails the
        main event loop must continue running. Callers guarantee the callback
        is awaitable; non-awaitable returns are ignored.
        """
        if self._on_new_product is None:
            return
        try:
            result = self._on_new_product(product_id)
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            logger.exception("on_new_product callback failed for %s (non-fatal)", product_id)

    def _drain_closed_subscriptions(self) -> None:
        """Unsubscribe closed positions from the price feed.

        The detector tracks product IDs closed via _close_bracket. We drain
        that set here and unsubscribe from the price feed. This fixes the
        previous approach where _cleanup_closed_positions tried to find
        closed brackets in the tracker, but _close_bracket had already
        removed them -- causing the unsubscribe to never fire.
        """
        closed_ids = self._detector.drain_closed_ids()
        if closed_ids:
            self._feed.unsubscribe(closed_ids)
            logger.info("Unsubscribed %d closed positions from price feed", len(closed_ids))

    async def _heartbeat_loop(self, interval: float = 60.0) -> None:
        """Periodic heartbeat to keep health file fresh for external monitors."""
        while self._running:
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=interval,
                )
                break
            except asyncio.TimeoutError:
                pass

            if self._health:
                try:
                    self._health.heartbeat()
                except OSError:
                    logger.exception("Heartbeat write failed (non-fatal)")
