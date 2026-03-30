"""
Core ratchet exit logic for Coinbase FCM futures.

Monitors active positions and progressively tightens stop-loss orders as
price moves favorably. The ratchet system:
  1. Moves broker SL to breakeven once a threshold is reached
  2. Ratchets soft stop (sl_price) forward in memory as MFE grows
  3. Trails broker stop 1 ratchet step behind the soft stop (from step 2+)
  4. Optionally extends TP when price approaches it

The soft stop is the primary exit mechanism; the broker stop is a
crash-recovery safety net that always trails 1 step behind to prevent
the race condition where both could fire at the same price level.

Called synchronously from the price feed after MFE/MAE updates.
Async order work (cancel/place) is dispatched via asyncio.create_task().
Soft stop level updates are always synchronous and never gated by
in-flight broker stop operations.
"""

import asyncio
import logging
import math

from guardian.coinbase.client import CoinbaseAPIError, CoinbaseClient
from guardian.coinbase.models import RatchetBracket, round_to_tick
from guardian.coinbase.position_tracker import CoinbasePositionTracker

logger = logging.getLogger("guardian.coinbase.ratchet")


class RatchetManager:
    """Manages ratchet stop-loss adjustments for active futures positions.

    Mirrors the TrailingStopManager pattern: sync evaluate(), async dispatch
    via create_task. SL and TP operations use separate in-flight guards so
    they can proceed concurrently (they modify independent orders).
    """

    def __init__(
        self,
        client: CoinbaseClient,
        tracker: CoinbasePositionTracker,
        dry_run: bool = False,
    ):
        self._client = client
        self._tracker = tracker
        self._dry_run = dry_run
        self._pending_tasks: set[asyncio.Task] = set()
        self._sl_in_flight: set[str] = set()
        self._tp_in_flight: set[str] = set()
        self._soft_stop_fired: set[str] = set()  # products that have triggered soft stop

    @property
    def sl_in_flight(self) -> set[str]:
        """Product IDs with in-flight SL operations (read-only view).

        Used by PositionDetector.check_order_health to skip health checks
        for brackets that have an active cancel-replace in progress.
        """
        return self._sl_in_flight

    def evaluate(self, bracket: RatchetBracket) -> None:
        """Evaluate a bracket for ratchet actions.

        Called synchronously from the price feed callback. Dispatches async
        order work via create_task when action is needed.

        Evaluation priority:
          0. Soft stop check (bid/ask breach -> immediate market order)
          1. SL operations: breakeven or ratchet (mutually exclusive per cycle)
          2. TP extension (independent of SL)

        Soft stop is the primary exit mechanism for thin markets. Broker-side
        stop-limit orders serve only as a crash-recovery safety net.
        """
        if bracket.status not in ("monitoring", "adjusting"):
            return

        if bracket.current_price is None:
            return

        # Update MFE/MAE (always, regardless of in-flight state)
        self._update_extremes(bracket)

        # Priority 0: Soft stop -- bid/ask breach triggers market order exit
        if bracket.product_id not in self._soft_stop_fired:
            if self._should_soft_stop(bracket):
                self._dispatch_soft_stop(bracket)
                return  # Nothing else matters after a soft stop

        # SL operations: breakeven or ratchet
        if not bracket.breakeven_hit:
            # Breakeven is fully async (cancel + place), needs in-flight guard
            if bracket.product_id not in self._sl_in_flight:
                if self._should_breakeven(bracket):
                    self._dispatch_breakeven(bracket)
        elif self._should_ratchet(bracket):
            # Soft stop always updates synchronously (never gated).
            # Broker stop trailing is async and guards internally.
            self._dispatch_ratchet(bracket)

        # TP operations: extension (independent of SL)
        if bracket.product_id not in self._tp_in_flight:
            if self._should_extend_tp(bracket):
                self._dispatch_tp_extension(bracket)

    # --- MFE/MAE tracking ---

    @staticmethod
    def _update_extremes(bracket: RatchetBracket) -> None:
        """Update max favorable and max adverse price from current price."""
        price = bracket.current_price
        if price is None:
            return

        if bracket.side == "LONG":
            if bracket.max_favorable_price is None or price > bracket.max_favorable_price:
                bracket.max_favorable_price = price
            if bracket.max_adverse_price is None or price < bracket.max_adverse_price:
                bracket.max_adverse_price = price
        else:  # SHORT
            if bracket.max_favorable_price is None or price < bracket.max_favorable_price:
                bracket.max_favorable_price = price
            if bracket.max_adverse_price is None or price > bracket.max_adverse_price:
                bracket.max_adverse_price = price

    # --- Soft stop logic ---

    @staticmethod
    def _should_soft_stop(bracket: RatchetBracket) -> bool:
        """Check if the executable price has breached the stop level.

        For LONG positions, the bid is the executable sell price.
        For SHORT positions, the ask is the executable buy price.
        Uses bid/ask (not last trade) because that is what actually fills.
        Falls back to current_price if bid/ask are not available.
        """
        if bracket.sl_price is None:
            return False

        if bracket.side == "LONG":
            # Sell stop: check bid
            check_price = bracket.current_bid or bracket.current_price
            if check_price is None:
                return False
            return check_price <= bracket.sl_price
        else:
            # Buy stop: check ask
            check_price = bracket.current_ask or bracket.current_price
            if check_price is None:
                return False
            return check_price >= bracket.sl_price

    def _dispatch_soft_stop(self, bracket: RatchetBracket) -> None:
        """Dispatch market order exit when soft stop is breached."""
        check_price = (
            bracket.current_bid if bracket.side == "LONG"
            else bracket.current_ask
        ) or bracket.current_price

        logger.warning(
            "SOFT STOP TRIGGERED: %s %s -- %s=%.4f breached SL=%.4f, "
            "submitting MARKET order",
            bracket.product_id,
            bracket.side,
            "bid" if bracket.side == "LONG" else "ask",
            check_price or 0,
            bracket.sl_price or 0,
        )

        self._soft_stop_fired.add(bracket.product_id)
        task = asyncio.create_task(
            self._execute_soft_stop(bracket),
            name=f"sl-softstop-{bracket.product_id}",
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._task_done)

    async def _execute_soft_stop(self, bracket: RatchetBracket) -> None:
        """Cancel all broker orders and submit market exit order.

        Defense-in-depth: after cancelling orders, verify the position still
        exists before submitting a market order. If the broker stop already
        filled (race condition), the position is gone and a market order
        would REVERSE the position -- opening the opposite direction.
        """
        product_id = bracket.product_id
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"

        # Cancel broker-side SL (safety net) if it exists
        if bracket.sl_order_id is not None:
            await self._cancel_order_safe(bracket.sl_order_id, product_id)
            bracket.sl_order_id = None

        # Cancel broker-side TP if it exists
        if bracket.tp_order_id is not None:
            await self._cancel_order_safe(bracket.tp_order_id, product_id)
            bracket.tp_order_id = None

        # Defense-in-depth: verify position still exists before market order.
        # If the broker stop already filled, position is flat -- a market
        # order here would REVERSE the position (open opposite direction).
        try:
            position = await self._client.get_position(product_id)
        except Exception:
            logger.warning(
                "Could not verify position %s exists -- "
                "proceeding with market order (fail-safe)",
                product_id,
                exc_info=True,
            )
            position = "unknown"  # Proceed if we cannot check

        if position is None:
            logger.warning(
                "SOFT STOP: position %s already closed (broker stop filled) "
                "-- skipping market order to prevent reversal",
                product_id,
            )
            self._tracker.persist()
            return

        # Submit market order to exit immediately
        try:
            order_id = await self._client.create_market_order(
                product_id=product_id,
                side=exit_side,
                size=str(bracket.quantity),
            )
            logger.warning(
                "SOFT STOP MARKET ORDER PLACED: %s %s %s qty=%d -> order %s",
                product_id, bracket.side, exit_side, bracket.quantity, order_id,
            )
        except Exception:
            logger.critical(
                "SOFT STOP MARKET ORDER FAILED for %s -- "
                "clearing soft-stop flag for retry on next evaluate cycle. "
                "Broker orders already cancelled; position is unprotected "
                "until retry succeeds.",
                product_id,
                exc_info=True,
            )
            # Clear the flag so the next evaluate() cycle retries the soft
            # stop. Position verification (above) prevents double-fill if a
            # previous attempt actually succeeded but threw a parse error.
            self._soft_stop_fired.discard(product_id)

        self._tracker.persist()

    # --- Breakeven logic ---

    @staticmethod
    def _should_breakeven(bracket: RatchetBracket) -> bool:
        """Check if price has moved enough to move SL to breakeven."""
        if bracket.breakeven_threshold is None or bracket.breakeven_buffer is None:
            return False
        if bracket.max_favorable_price is None:
            return False

        threshold_distance = bracket.breakeven_threshold * bracket.tick_size
        if bracket.side == "LONG":
            return bracket.max_favorable_price >= bracket.entry_price + threshold_distance
        else:
            return bracket.max_favorable_price <= bracket.entry_price - threshold_distance

    def _breakeven_price(self, bracket: RatchetBracket) -> float:
        """Calculate the breakeven stop-loss price."""
        buffer_distance = bracket.breakeven_buffer * bracket.tick_size
        if bracket.side == "LONG":
            raw = bracket.entry_price + buffer_distance
        else:
            raw = bracket.entry_price - buffer_distance
        return round_to_tick(raw, bracket.tick_size)

    def _dispatch_breakeven(self, bracket: RatchetBracket) -> None:
        """Dispatch async breakeven SL adjustment."""
        new_sl = self._breakeven_price(bracket)

        # Only move SL if it improves the position
        if bracket.sl_price is not None:
            if bracket.side == "LONG" and new_sl <= bracket.sl_price:
                bracket.breakeven_hit = True
                return
            if bracket.side == "SHORT" and new_sl >= bracket.sl_price:
                bracket.breakeven_hit = True
                return

        logger.info(
            "BREAKEVEN: %s %s SL %.4f -> %.4f (threshold=%d ticks reached)",
            bracket.product_id,
            bracket.side,
            bracket.sl_price or 0,
            new_sl,
            bracket.breakeven_threshold or 0,
        )
        self._sl_in_flight.add(bracket.product_id)
        task = asyncio.create_task(
            self._move_to_breakeven(bracket, new_sl),
            name=f"sl-breakeven-{bracket.product_id}",
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._task_done)

    # --- Ratchet step logic ---

    @staticmethod
    def _expected_ratchets(bracket: RatchetBracket) -> int:
        """Calculate how many ratchet steps the current MFE warrants."""
        if bracket.ratchet_step is None or bracket.ratchet_step <= 0:
            return 0
        favorable = bracket.favorable_ticks()
        if favorable <= 0:
            return 0
        return int(math.floor(favorable / bracket.ratchet_step))

    def _should_ratchet(self, bracket: RatchetBracket) -> bool:
        """Check if a new ratchet step should be applied."""
        expected = self._expected_ratchets(bracket)
        if expected <= bracket.ratchet_count:
            return False
        if bracket.ratchet_count >= bracket.max_ratchets:
            return False
        return True

    def _ratchet_sl_price(self, bracket: RatchetBracket, ratchet_count: int) -> float:
        """Calculate the stop-loss price for a given ratchet count."""
        if bracket.ratchet_step is None or bracket.sl_trail_ratio is None:
            return bracket.sl_price or bracket.entry_price

        move_ticks = ratchet_count * bracket.ratchet_step * bracket.sl_trail_ratio
        if bracket.side == "LONG":
            raw = bracket.entry_price + (move_ticks * bracket.tick_size)
        else:
            raw = bracket.entry_price - (move_ticks * bracket.tick_size)
        return round_to_tick(raw, bracket.tick_size)

    def _dispatch_ratchet(self, bracket: RatchetBracket) -> None:
        """Update soft stop level and optionally trail broker stop.

        Soft stop (sl_price) always updates synchronously -- never gated
        by in-flight broker operations. Broker stop trails 1 ratchet step
        behind the soft stop starting at ratchet_count >= 2 (step 1 keeps
        broker at breakeven). The 1-step gap prevents the race condition
        where both soft stop and broker stop fire at the same price.
        """
        expected = self._expected_ratchets(bracket)
        # Cap at max_ratchets
        target_count = min(expected, bracket.max_ratchets)
        new_sl = self._ratchet_sl_price(bracket, target_count)

        # Never ratchet backwards -- but update count to prevent hot-loop
        if bracket.sl_price is not None:
            if bracket.side == "LONG" and new_sl <= bracket.sl_price:
                bracket.ratchet_count = target_count
                return
            if bracket.side == "SHORT" and new_sl >= bracket.sl_price:
                bracket.ratchet_count = target_count
                return

        old_sl = bracket.sl_price

        # Always update soft stop synchronously. The event loop persists
        # after evaluate() returns, so no explicit persist needed here.
        bracket.sl_price = new_sl
        bracket.ratchet_count = target_count

        # Trail broker stop 1 step behind (async, from ratchet >= 2)
        if target_count >= 2 and bracket.product_id not in self._sl_in_flight:
            new_broker_sl = self._ratchet_sl_price(bracket, target_count - 1)
            if self._should_trail_broker_stop(bracket, new_broker_sl):
                logger.info(
                    "RATCHET: %s %s step %d soft_stop %.4f -> %.4f, "
                    "broker_stop %.4f -> %.4f (MFE=%.4f)",
                    bracket.product_id,
                    bracket.side,
                    target_count,
                    old_sl or 0,
                    new_sl,
                    bracket.broker_sl_price or 0,
                    new_broker_sl,
                    bracket.max_favorable_price or 0,
                )
                self._sl_in_flight.add(bracket.product_id)
                task = asyncio.create_task(
                    self._trail_broker_stop(bracket, new_broker_sl),
                    name=f"sl-ratchet-{bracket.product_id}",
                )
                self._pending_tasks.add(task)
                task.add_done_callback(self._task_done)
                return

        logger.info(
            "RATCHET: %s %s step %d soft_stop %.4f -> %.4f "
            "(broker_stop=%.4f, MFE=%.4f)",
            bracket.product_id,
            bracket.side,
            target_count,
            old_sl or 0,
            new_sl,
            bracket.broker_sl_price or 0,
            bracket.max_favorable_price or 0,
        )

    @staticmethod
    def _should_trail_broker_stop(
        bracket: RatchetBracket, new_broker_sl: float
    ) -> bool:
        """Check if broker stop should move to a better (tighter) level."""
        if bracket.broker_sl_price is None:
            return True
        if bracket.side == "LONG":
            return new_broker_sl > bracket.broker_sl_price
        else:
            return new_broker_sl < bracket.broker_sl_price

    # --- TP extension logic ---

    def _should_extend_tp(self, bracket: RatchetBracket) -> bool:
        """Check if TP should be extended as price approaches it."""
        if not bracket.extend_tp:
            return False
        if bracket.tp_price is None or bracket.current_price is None:
            return False
        if bracket.ratchet_step is None:
            return False

        proximity_ticks = 2 * bracket.ratchet_step
        proximity_distance = proximity_ticks * bracket.tick_size

        if bracket.side == "LONG":
            return bracket.current_price >= bracket.tp_price - proximity_distance
        else:
            return bracket.current_price <= bracket.tp_price + proximity_distance

    def _new_tp_price(self, bracket: RatchetBracket) -> float | None:
        """Calculate the extended take-profit price."""
        if bracket.tp_price is None or bracket.current_price is None:
            return None
        if bracket.ratchet_step is None:
            return None

        extension_ticks = bracket.ratchet_step * bracket.tp_extension_ratio
        extension_distance = extension_ticks * bracket.tick_size

        if bracket.side == "LONG":
            raw = bracket.tp_price + extension_distance
        else:
            raw = bracket.tp_price - extension_distance
        return round_to_tick(raw, bracket.tick_size)

    def _dispatch_tp_extension(self, bracket: RatchetBracket) -> None:
        """Dispatch async TP extension via edit_order."""
        new_tp = self._new_tp_price(bracket)
        if new_tp is None:
            return

        # Only extend in the favorable direction
        if bracket.tp_price is not None:
            if bracket.side == "LONG" and new_tp <= bracket.tp_price:
                return
            if bracket.side == "SHORT" and new_tp >= bracket.tp_price:
                return

        logger.info(
            "TP EXTENSION: %s %s TP %.4f -> %.4f (price approaching)",
            bracket.product_id,
            bracket.side,
            bracket.tp_price or 0,
            new_tp,
        )
        self._tp_in_flight.add(bracket.product_id)
        task = asyncio.create_task(
            self._extend_take_profit(bracket, new_tp),
            name=f"tp-extend-{bracket.product_id}",
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._task_done)

    # --- Async order operations ---

    async def _move_to_breakeven(self, bracket: RatchetBracket, new_sl: float) -> None:
        """Cancel old SL and place new SL at breakeven.

        If cancel fails with non-400 error, abort -- keep current SL as a
        safer fallback than leaving the position unprotected.
        """
        product_id = bracket.product_id

        # Cancel existing SL
        if bracket.sl_order_id is not None:
            cancelled = await self._cancel_order_safe(bracket.sl_order_id, product_id)
            if not cancelled:
                return  # Keep current SL

        # Verify position still exists after cancel. _cancel_order_safe
        # returns True for both "already cancelled" and "already filled".
        # If the SL filled, the position is flat -- placing a new stop
        # would open an unintended opposite position.
        try:
            position = await self._client.get_position(product_id)
        except Exception:
            logger.warning(
                "Could not verify position %s after SL cancel -- "
                "proceeding with breakeven (fail-safe)",
                product_id,
                exc_info=True,
            )
            position = "unknown"

        if position is None:
            logger.warning(
                "BREAKEVEN: position %s gone after SL cancel (stop filled) "
                "-- aborting to prevent orphaned order",
                product_id,
            )
            bracket.sl_order_id = None
            self._tracker.persist()
            return

        # Place new SL at breakeven
        new_order_id = await self._place_stop_loss(bracket, new_sl)
        if new_order_id is None:
            logger.critical(
                "BREAKEVEN SL PLACEMENT FAILED for %s -- "
                "position may be UNPROTECTED after cancel. "
                "Recovery required on next health check.",
                product_id,
            )
            bracket.sl_order_id = None
            # Leave breakeven_hit=False so the next evaluate cycle retries
            self._tracker.persist()
            return

        bracket.sl_order_id = new_order_id
        bracket.sl_price = new_sl
        bracket.broker_sl_price = new_sl
        bracket.breakeven_hit = True
        self._tracker.persist()

        logger.info(
            "Breakeven SL set for %s: broker_stop=%.4f, soft_stop=%.4f (order %s)",
            product_id, new_sl, new_sl, new_order_id,
        )

    async def _trail_broker_stop(
        self, bracket: RatchetBracket, new_broker_sl: float
    ) -> None:
        """Cancel old broker stop and place new one trailing 1 step behind.

        Protects accumulated profit while maintaining a 1-step gap from the
        soft stop level. If cancel or placement fails, the broker stop stays
        at its previous level (still provides some crash protection).
        """
        product_id = bracket.product_id

        if bracket.sl_order_id is not None:
            cancelled = await self._cancel_order_safe(bracket.sl_order_id, product_id)
            if not cancelled:
                return  # Keep current broker stop

        # Verify position still exists after cancel. _cancel_order_safe
        # returns True for both "already cancelled" and "already filled".
        # If the SL filled, the position is flat -- placing a new stop
        # would open an unintended opposite position.
        try:
            position = await self._client.get_position(product_id)
        except Exception:
            logger.warning(
                "Could not verify position %s after SL cancel -- "
                "proceeding with broker trail (fail-safe)",
                product_id,
                exc_info=True,
            )
            position = "unknown"

        if position is None:
            logger.warning(
                "TRAIL: position %s gone after SL cancel (stop filled) "
                "-- aborting to prevent orphaned order",
                product_id,
            )
            bracket.sl_order_id = None
            self._tracker.persist()
            return

        new_order_id = await self._place_stop_loss(bracket, new_broker_sl)
        if new_order_id is None:
            logger.critical(
                "BROKER STOP TRAIL FAILED for %s -- "
                "crash protection at stale level %.4f. "
                "Recovery required on next health check.",
                product_id,
                bracket.broker_sl_price or 0,
            )
            bracket.sl_order_id = None
            self._tracker.persist()
            return

        bracket.sl_order_id = new_order_id
        bracket.broker_sl_price = new_broker_sl
        self._tracker.persist()

        logger.info(
            "Broker stop trailed for %s: %.4f (order %s)",
            product_id, new_broker_sl, new_order_id,
        )

    async def _extend_take_profit(self, bracket: RatchetBracket, new_tp: float) -> None:
        """Cancel existing TP and place a new one at the extended price.

        Coinbase edit_order does not work reliably for FCM futures
        (INVALID_EDITED_SIZE errors), so we use cancel-replace instead.
        """
        product_id = bracket.product_id
        if bracket.tp_order_id is None:
            logger.warning("No TP order to extend for %s", product_id)
            return

        # Cancel existing TP
        cancelled = await self._cancel_order_safe(bracket.tp_order_id, product_id)
        if not cancelled:
            return  # Keep current TP

        # Place new TP at extended price
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"
        try:
            new_order_id = await self._client.create_limit_order(
                product_id=product_id,
                side=exit_side,
                size=str(bracket.quantity),
                price=str(new_tp),
            )
            bracket.tp_order_id = new_order_id
            bracket.tp_price = new_tp
            self._tracker.persist()

            logger.info(
                "TP extended for %s: %.4f (order %s)",
                product_id, new_tp, new_order_id,
            )
        except CoinbaseAPIError as exc:
            logger.error(
                "Failed to place extended TP for %s: %s -- TP may be missing",
                product_id, exc,
            )
            bracket.tp_order_id = None
            self._tracker.persist()

    # --- Order helpers ---

    async def _cancel_order_safe(self, order_id: str, product_id: str) -> bool:
        """Cancel an order, returning True on success or already-cancelled.

        Returns False if the cancel fails with a non-trivial error,
        signaling the caller to abort the operation.
        """
        try:
            result = await self._client.cancel_order(order_id)
            if result:
                logger.debug("Cancelled order %s for %s", order_id, product_id)
                return True
            else:
                logger.error(
                    "Cancel order %s for %s returned failure -- aborting adjustment",
                    order_id, product_id,
                )
                return False
        except CoinbaseAPIError as exc:
            error_str = str(exc).lower()
            # Already filled/cancelled is not an error
            if "not found" in error_str or "already" in error_str:
                logger.debug(
                    "Order %s for %s already cancelled/filled", order_id, product_id,
                )
                return True
            logger.error(
                "Failed to cancel order %s for %s: %s -- aborting adjustment",
                order_id, product_id, exc,
            )
            return False
        except Exception as exc:
            logger.error(
                "Unexpected error cancelling order %s for %s: %r -- aborting adjustment",
                order_id, product_id, exc,
            )
            return False

    async def _place_stop_loss(
        self, bracket: RatchetBracket, stop_price: float
    ) -> str | None:
        """Place a stop-limit order as a crash-recovery safety net.

        The primary exit mechanism is the soft stop (client-side bid/ask
        monitoring + market order). This broker-side stop-limit only fires
        if GUARDIAN crashes. The limit_price includes a slippage buffer
        so it fills even on thin books.
        """
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"
        slippage = bracket.sl_slippage_ticks * bracket.tick_size
        if exit_side == "SELL":
            limit_price = round_to_tick(stop_price - slippage, bracket.tick_size)
        else:
            limit_price = round_to_tick(stop_price + slippage, bracket.tick_size)
        try:
            order_id = await self._client.create_stop_limit_order(
                product_id=bracket.product_id,
                side=exit_side,
                size=str(bracket.quantity),
                stop_price=str(stop_price),
                limit_price=str(limit_price),
            )
            return order_id
        except CoinbaseAPIError:
            logger.critical(
                "Stop-loss placement failed for %s at %.4f",
                bracket.product_id, stop_price,
                exc_info=True,
            )
            return None
        except Exception:
            logger.critical(
                "Unexpected error placing stop-loss for %s at %.4f",
                bracket.product_id, stop_price,
                exc_info=True,
            )
            return None

    # --- Task lifecycle ---

    def _task_done(self, task: asyncio.Task) -> None:
        """Handle completed async tasks: log exceptions, clear in-flight.

        Task names encode the operation type and product_id:
          sl-breakeven-{product_id}  -> clears _sl_in_flight
          sl-ratchet-{product_id}    -> clears _sl_in_flight
          tp-extend-{product_id}     -> clears _tp_in_flight
        """
        self._pending_tasks.discard(task)

        name = task.get_name()
        # Task names: {type}-{action}-{product_id}
        # product_id may contain hyphens, so split on second hyphen
        parts = name.split("-", 2)
        if len(parts) == 3:
            op_type, _, product_id = parts
            if op_type == "tp":
                self._tp_in_flight.discard(product_id)
            else:
                self._sl_in_flight.discard(product_id)

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Ratchet task '%s' failed with unhandled exception: %r",
                name, exc,
            )

    async def shutdown(self) -> None:
        """Cancel all pending tasks and wait for completion."""
        for task in list(self._pending_tasks):
            task.cancel()
        if self._pending_tasks:
            await asyncio.gather(*self._pending_tasks, return_exceptions=True)
        self._pending_tasks.clear()
        self._sl_in_flight.clear()
        self._tp_in_flight.clear()
        self._soft_stop_fired.clear()
