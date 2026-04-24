"""
Core ratchet exit logic for Coinbase FCM futures.

Monitors active positions and progressively tightens the soft stop as
price moves favorably. The ratchet system:
  1. Moves the soft stop (sl_price) to breakeven once a threshold is reached
  2. Ratchets the soft stop forward in memory as MFE grows

The soft stop is the primary exit mechanism and fires as a client-side
market order (priority 0 in evaluate). The broker disaster stop sits at
a wide fixed distance (default_sl_ticks * disaster_stop_multiplier) from
entry, is placed once at adoption, and is never touched here -- it only
fires if GUARDIAN crashes or the network fails (Phase 3, GUARDIAN-32).

Called synchronously from the price feed after MFE/MAE updates. Async
order work (market-order soft-stop exit) is dispatched via
asyncio.create_task(). Soft stop level updates are always synchronous.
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
        self._soft_stop_fired: set[str] = set()  # products that have triggered soft stop

    @property
    def sl_in_flight(self) -> set[str]:
        """Product IDs with in-flight SL operations (read-only view).

        Used by PositionDetector.check_order_health to skip health checks
        for brackets that have an active cancel-replace in progress.
        """
        return self._sl_in_flight

    def on_position_closed(self, product_id: str) -> None:
        """Clear per-position state for a closed bracket.

        Called by PositionDetector._close_bracket after the bracket is
        removed from the tracker. Without this cleanup, a new position
        adopted with the same product_id inherits stale state:

          - ``_soft_stop_fired``: evaluate() would skip priority-0 soft stop
            dispatch on the new position (fall-through, not blocking, but
            surprising).
          - ``_sl_in_flight``: evaluate()'s breakeven/ratchet dispatch guard
            is ``if product not in _sl_in_flight`` -- stale membership BLOCKS
            breakeven forever. This was the live SLR bug observed
            2026-04-21: prior soft-stop close left SLR in the set, the new
            LONG position adopted 3 minutes later never ratcheted despite
            +123 ticks of favorable move.

        This is a post-close hook, not a race-safe state machine: the
        caller must guarantee no in-flight ratchet tasks are still
        executing for this product_id. In practice, close runs after
        position verification succeeds or after offline-detection, so
        any outstanding tasks have already completed via _task_done.
        """
        self._sl_in_flight.discard(product_id)
        self._soft_stop_fired.discard(product_id)

    def evaluate(self, bracket: RatchetBracket) -> None:
        """Evaluate a bracket for ratchet actions.

        Called synchronously from the price feed callback. Dispatches async
        order work via create_task when action is needed.

        Evaluation priority:
          0. Soft stop check (bid/ask breach -> immediate market order)
          1. SL operations: breakeven or ratchet (mutually exclusive per cycle)

        Soft stop is the primary exit mechanism for thin markets. Broker-side
        stop-limit orders serve only as a crash-recovery safety net.

        Take-profit handling is owned by the TP ladder (set at adoption) or
        a single static TP when no ladder is configured; no runtime TP
        dispatch happens here.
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
            if self._should_breakeven(bracket):
                self._apply_breakeven(bracket)
        elif self._should_ratchet(bracket):
            # Soft stop updates synchronously in memory. Phase 3: broker
            # disaster stop is static -- ratchet does NOT touch it.
            self._dispatch_ratchet(bracket)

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
            bracket.current_bid if bracket.side == "LONG" else bracket.current_ask
        ) or bracket.current_price

        logger.warning(
            "SOFT STOP TRIGGERED: %s %s -- %s=%.4f breached SL=%.4f, submitting MARKET order",
            bracket.product_id,
            bracket.side,
            "bid" if bracket.side == "LONG" else "ask",
            check_price or 0,
            bracket.sl_price or 0,
        )

        self._soft_stop_fired.add(bracket.product_id)
        self._sl_in_flight.add(bracket.product_id)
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

        FCM venue rejects reduce_only (COINBASE_QUIRKS.md #2), so any resting
        TP-ladder rung surviving this cancel-phase would OPEN a position in
        the opposite direction after the market close. Rungs are therefore
        cancelled BEFORE the market order, synchronously.
        """
        product_id = bracket.product_id
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"

        # Cancel TP-ladder rungs FIRST (safety seam: a stale rung fill after
        # position close reverses the position).
        await self._cancel_ladder_rungs(bracket)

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
                "Could not verify position %s exists -- proceeding with market order (fail-safe)",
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
                product_id,
                bracket.side,
                exit_side,
                bracket.quantity,
                order_id,
            )
            # S2 (GUARDIAN-35): defer close_reason + realized_pnl until the
            # position detector's next health-check cycle confirms the
            # broker position is flat via get_position() == None. Pre-
            # populating here caused the 04-22 SLR incident: GUARDIAN
            # journaled realized_pnl=-115.99 against a phantom LONG while
            # the real broker state was SHORT, because the market order
            # submit was treated as proof-of-close. The soft_stop_pending
            # flag parks the bracket between submit and verified flat;
            # position_detector._check_bracket_orders resolves it.
            bracket.soft_stop_pending = True
            bracket.soft_stop_order_id = order_id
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
            self._sl_in_flight.discard(product_id)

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

    def _apply_breakeven(self, bracket: RatchetBracket) -> None:
        """Move the soft stop to breakeven in memory.

        Phase 3 (GUARDIAN-32): breakeven no longer cancels and re-places the
        broker stop. The broker disaster stop is static (at
        default_sl_ticks * disaster_stop_multiplier from entry) and never
        moves. Only the in-memory soft stop (sl_price) advances, and the
        next soft-stop check in evaluate() will fire on that level.
        """
        new_sl = self._breakeven_price(bracket)

        # Only move SL if it improves the position
        if bracket.sl_price is not None:
            if bracket.side == "LONG" and new_sl <= bracket.sl_price:
                bracket.breakeven_hit = True
                return
            if bracket.side == "SHORT" and new_sl >= bracket.sl_price:
                bracket.breakeven_hit = True
                return

        old_sl = bracket.sl_price
        bracket.sl_price = new_sl
        bracket.breakeven_hit = True
        logger.info(
            "BREAKEVEN: %s %s soft_stop %.4f -> %.4f (threshold=%d ticks, "
            "broker disaster stop unchanged @ %.4f)",
            bracket.product_id,
            bracket.side,
            old_sl or 0,
            new_sl,
            bracket.breakeven_threshold or 0,
            bracket.broker_sl_price or 0,
        )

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
        """Update the soft stop level in memory.

        Phase 3 (GUARDIAN-32): broker disaster stop is static -- this
        method does NOT cancel or re-place it. Only the in-memory soft
        stop (sl_price) advances; the next soft-stop check in evaluate()
        fires on that level as a client-side market order.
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
        bracket.sl_price = new_sl
        bracket.ratchet_count = target_count

        logger.info(
            "RATCHET: %s %s step %d soft_stop %.4f -> %.4f "
            "(broker disaster stop unchanged @ %.4f, MFE=%.4f)",
            bracket.product_id,
            bracket.side,
            target_count,
            old_sl or 0,
            new_sl,
            bracket.broker_sl_price or 0,
            bracket.max_favorable_price or 0,
        )

    # --- Order helpers ---

    async def _cancel_ladder_rungs(self, bracket: RatchetBracket) -> None:
        """Synchronously cancel all resting TP-ladder rungs.

        Called before any position-closing action. FCM does not support
        reduce_only on futures, so a rung surviving the close phase would
        fill as an OPENING order in the opposite direction.

        Cancels are best-effort but sequential -- we record which rungs did
        not cancel cleanly. Rungs that returned a terminal-state failure
        (already filled) are treated as cancelled since they cannot fire.
        """
        if not bracket.tp_ladder_orders:
            return
        product_id = bracket.product_id
        rungs_to_cancel = list(bracket.tp_ladder_orders)
        remaining: list[tuple[int, str]] = []
        for rung_idx, order_id in rungs_to_cancel:
            cancelled = await self._cancel_order_safe(order_id, product_id)
            if cancelled:
                logger.info(
                    "Cancelled TP ladder rung %d (%s) for %s before close",
                    rung_idx,
                    order_id,
                    product_id,
                )
            else:
                logger.critical(
                    "FAILED to cancel TP ladder rung %d (%s) for %s before close -- "
                    "rung may still be LIVE on exchange. A fill after position "
                    "close would REVERSE position. Manual check required.",
                    rung_idx,
                    order_id,
                    product_id,
                )
                remaining.append((rung_idx, order_id))
        bracket.tp_ladder_orders = remaining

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
                    order_id,
                    product_id,
                )
                return False
        except CoinbaseAPIError as exc:
            error_str = str(exc).lower()
            # Already filled/cancelled is not an error
            if "not found" in error_str or "already" in error_str:
                logger.debug(
                    "Order %s for %s already cancelled/filled",
                    order_id,
                    product_id,
                )
                return True
            logger.error(
                "Failed to cancel order %s for %s: %s -- aborting adjustment",
                order_id,
                product_id,
                exc,
            )
            return False
        except Exception as exc:
            logger.error(
                "Unexpected error cancelling order %s for %s: %r -- aborting adjustment",
                order_id,
                product_id,
                exc,
            )
            return False

    # --- Task lifecycle ---

    def _task_done(self, task: asyncio.Task) -> None:
        """Handle completed async tasks: log exceptions, clear in-flight.

        Task names encode the operation type and product_id. Phase 3
        (GUARDIAN-32) leaves only soft-stop exit tasks here -- the broker
        disaster stop is static and never cancel-replaced from this module.
          sl-softstop-{product_id}  -> clears _sl_in_flight (unless soft
                                       stop fired; see below)
        """
        self._pending_tasks.discard(task)

        name = task.get_name()
        # Task names: {type}-{action}-{product_id}
        # product_id may contain hyphens, so split on second hyphen
        parts = name.split("-", 2)
        if len(parts) == 3:
            op_type, _, product_id = parts
            if op_type == "sl":
                # Don't clear sl_in_flight for soft stop exits -- the
                # health check must not re-place a broker SL on a position
                # being closed. Cleaned up when bracket is removed.
                if product_id not in self._soft_stop_fired:
                    self._sl_in_flight.discard(product_id)

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Ratchet task '%s' failed with unhandled exception: %r",
                name,
                exc,
            )

    async def shutdown(self) -> None:
        """Cancel all pending tasks and wait for completion."""
        for task in list(self._pending_tasks):
            task.cancel()
        if self._pending_tasks:
            await asyncio.gather(*self._pending_tasks, return_exceptions=True)
        self._pending_tasks.clear()
        self._sl_in_flight.clear()
        self._soft_stop_fired.clear()
