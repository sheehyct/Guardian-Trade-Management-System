"""
Position discovery and adoption for Coinbase FCM futures.

Detects open positions via the Coinbase API and reconciles them with
the local state tracker. Handles:
  - Startup: adopt new positions, resume monitoring, detect offline closes
  - Mid-run: periodic re-scan for manually entered trades
  - Health check: verify TP/SL orders still open, re-create if missing
"""

import json
import logging
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from guardian.coinbase.client import CoinbaseAPIError, CoinbaseClient
from guardian.coinbase.config import (
    CoinbaseGuardianConfig,
    InstrumentConfig,
    TPLadderRung,
)
from guardian.coinbase.models import (
    CompletedFuturesTrade,
    RatchetBracket,
    compute_futures_pnl,
    round_to_tick,
)
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.tp_ladder import TPLadder

logger = logging.getLogger("guardian.coinbase.detector")


class PositionDetector:
    """Discovers positions on Coinbase and reconciles with local state.

    On startup and periodically during runtime, the detector:
    1. Fetches all open positions from the broker
    2. Compares with locally tracked positions
    3. Adopts new positions (places TP/SL orders)
    4. Journals positions closed while offline
    5. Verifies order health for active positions
    """

    def __init__(
        self,
        client: CoinbaseClient,
        tracker: CoinbasePositionTracker,
        config: CoinbaseGuardianConfig,
        dry_run: bool = False,
        sl_in_flight: set[str] | None = None,
        on_position_closed: Callable[[str], None] | None = None,
        on_position_diverged: Callable[[RatchetBracket, str], None] | None = None,
    ):
        self._client = client
        self._tracker = tracker
        self._config = config
        self._journal_path = config.trade_journal_path
        self._completed_trades: list[CompletedFuturesTrade] = []
        # NB: explicit None check, not `sl_in_flight or set()` -- an empty set
        # is falsy, so `or set()` would silently create a NEW set instead of
        # sharing the caller's reference. That broke the intended share with
        # RatchetManager.sl_in_flight and defeated the health-check skip guard.
        self._sl_in_flight = sl_in_flight if sl_in_flight is not None else set()
        # Callback invoked with product_id after a bracket is removed from the
        # tracker. Wired to RatchetManager.on_position_closed so stale
        # per-position state (_soft_stop_fired, _sl_in_flight) is cleared;
        # otherwise a new position with the same product_id inherits the
        # blocked-dispatch state from the previous lifetime.
        self._on_position_closed = on_position_closed
        # S3 (GUARDIAN-35): callback invoked once per bracket when per-scan
        # reconciliation detects divergence from broker truth. Receives the
        # bracket (now in status="diverged") and the human-readable reason.
        # Phase 8a Telegram will replace the default log-only hook with a
        # remote alert. Must not raise -- exceptions are caught and logged.
        self._on_position_diverged = on_position_diverged
        self._closed_product_ids: set[str] = set()
        self._warned_no_config: set[str] = set()  # suppress repeated warnings
        # S1b (GUARDIAN-34): product_ids we have already warned about for the
        # current bracket lifetime regarding FIFO-fungibility add-on detection.
        # Cleared when the bracket closes so a re-adoption can warn again on
        # the first add-on after that.
        self._addon_warned_ids: set[str] = set()
        self._load_journal()

    @property
    def completed_trades(self) -> list[CompletedFuturesTrade]:
        """Trades journaled from offline close detection."""
        return list(self._completed_trades)

    def drain_closed_ids(self) -> set[str]:
        """Return and clear the set of product IDs closed since last drain.

        Called by the event loop to unsubscribe closed products from the
        price feed. Draining prevents the set from growing unbounded.
        """
        ids = self._closed_product_ids.copy()
        self._closed_product_ids.clear()
        return ids

    async def detect_positions(self, skip_products: set[str] | None = None) -> list[RatchetBracket]:
        """Full reconciliation: fetch broker positions, reconcile with state.

        Args:
            skip_products: product_ids to NOT adopt. Used by S1a startup
                reconciliation to honor "skip this session" menu decisions
                so that the periodic scan loop does not silently auto-adopt
                a position the operator explicitly chose to leave alone.

        Returns list of newly adopted brackets (positions not previously tracked).
        """
        try:
            broker_positions = await self._client.list_positions()
        except CoinbaseAPIError as exc:
            logger.error("Failed to fetch positions from Coinbase: %s", exc)
            return []

        # S3 (GUARDIAN-35): per-scan divergence detection runs BEFORE the
        # adoption/resume loop. If any tracked bracket's broker counterpart
        # violates the S1a invariant (side mismatch or broker_qty <
        # managed_quantity), transition it to status="diverged" and fire
        # the on_position_diverged hook. The skip guards in
        # check_order_health, _check_for_addon, and ratchet_manager.evaluate
        # then halt all management activity for that bracket until the
        # operator resolves it via the S1a startup menu on next restart.
        self._mark_diverged_brackets(broker_positions)

        broker_ids = set()
        new_brackets = []

        for pos in broker_positions:
            product_id = self._extract_product_id(pos)
            if product_id is None:
                continue
            broker_ids.add(product_id)

            if skip_products and product_id in skip_products:
                logger.debug("Skipping adoption of %s -- product in skip_set", product_id)
                continue

            existing = self._tracker.get_position(product_id)
            if existing is not None:
                # Already tracked -- resume monitoring. Check first for an
                # add-on that happened outside GUARDIAN's visibility while a
                # long_term_hold is active: broker qty grew above what we
                # observed at adoption, meaning the exchange will FIFO-close
                # the long-term contracts first when GUARDIAN exits the
                # managed slice. One-shot WARNING per bracket lifetime.
                self._check_for_addon(pos, existing)
                logger.debug("Resuming monitoring for %s", product_id)
                continue

            # New position -- adopt it
            bracket = await self._adopt_position(pos)
            if bracket is not None:
                new_brackets.append(bracket)

        # Detect positions closed while offline
        await self._detect_offline_closes(broker_ids)

        return new_brackets

    async def check_order_health(self) -> None:
        """Verify that TP/SL orders are still open for all active positions.

        If an order is missing (filled, cancelled, or expired):
        - Position still on broker: re-create the missing order
        - Position gone: mark closed
        """
        active = self._tracker.get_active_positions()
        if not active:
            return

        for bracket in active:
            if bracket.status == "adjusting":
                continue  # Skip brackets with in-flight operations
            # S3 (GUARDIAN-35): diverged brackets are halted. We do not want
            # the health check to re-place TP/SL or attempt to journal an
            # offline close -- the operator resolves divergence via the
            # S1a startup menu on next restart. Skipping here keeps the
            # bracket visible in the tracker and the diverged_reason intact.
            if bracket.status == "diverged":
                logger.debug(
                    "Skipping health check for %s (status=diverged: %s)",
                    bracket.product_id,
                    bracket.diverged_reason,
                )
                continue
            if bracket.product_id in self._sl_in_flight:
                logger.debug(
                    "Skipping health check for %s (SL operation in flight)",
                    bracket.product_id,
                )
                continue

            await self._check_bracket_orders(bracket)

    async def _check_bracket_orders(self, bracket: RatchetBracket) -> None:
        """Check TP and SL order health for a single bracket."""
        product_id = bracket.product_id

        # Check if the position still exists on the broker
        try:
            position = await self._client.get_position(product_id)
        except CoinbaseAPIError as exc:
            logger.warning("Failed to check position %s on broker: %s", product_id, exc)
            return

        if position is None:
            # S2 (GUARDIAN-35): verified-flat attribution for pending soft
            # stops. _execute_soft_stop now defers close_reason / realized_pnl
            # so we can confirm the broker is actually flat before journaling.
            # This is the branch that prevents the 04-22 SLR false-journal
            # (market-order submit was treated as proof-of-close while the
            # real broker state was SHORT).
            if bracket.soft_stop_pending:
                await self._resolve_pending_soft_stop(bracket)
                return
            # Position closed on broker. Phase 3 (GUARDIAN-32): if the
            # disaster stop order fired (terminal FILLED), pre-set
            # close_reason so the journal records "disaster_stop_triggered"
            # rather than the generic "closed_while_offline". _close_bracket's
            # effective_reason logic preserves a pre-set reason.
            if bracket.close_reason is None and bracket.sl_order_id is not None:
                if await self._sl_order_filled(bracket.sl_order_id):
                    bracket.close_reason = "disaster_stop_triggered"
                    logger.critical(
                        "DISASTER STOP TRIGGERED for %s: broker stop-limit "
                        "order %s filled. Investigate GUARDIAN runtime state "
                        "(process alive, WS feed connected, VPS health).",
                        product_id,
                        bracket.sl_order_id,
                    )
            await self._close_bracket(bracket, "closed_while_offline")
            return

        # S2 (GUARDIAN-35): soft stop is submitted but broker hasn't reported
        # flat yet. The TP/SL orders have already been cancelled in
        # _execute_soft_stop, so the health-check re-placement paths below
        # would race new orders into a closing position. Wait for flat.
        if bracket.soft_stop_pending:
            logger.info(
                "Soft stop pending for %s (order %s) -- broker still reports "
                "non-flat position, waiting for verified flat before journaling",
                product_id,
                bracket.soft_stop_order_id,
            )
            return

        # TP ladder rung fills (partial closes) -- polling-based detection
        # since the Coinbase side has no WebSocket account/fill stream.
        if bracket.tp_ladder_orders:
            await self._check_ladder_rungs(bracket)

        # Check SL order
        if bracket.sl_order_id is not None:
            sl_ok = await self._is_order_open(bracket.sl_order_id)
            if not sl_ok:
                logger.warning(
                    "SL order %s missing for %s -- re-creating",
                    bracket.sl_order_id,
                    product_id,
                )
                await self._recreate_stop_loss(bracket)
        elif bracket.status == "monitoring":
            # Phase 3: no broker disaster stop tracked (initial placement at
            # adoption failed, or order was cancelled externally). Attempt
            # to re-place at the original disaster level.
            logger.warning(
                "No broker SL for %s -- attempting to re-place disaster stop at %.4f",
                product_id,
                bracket.broker_sl_price or 0,
            )
            await self._recreate_stop_loss(bracket)

        # Check TP order
        if bracket.tp_order_id is not None:
            tp_ok = await self._is_order_open(bracket.tp_order_id)
            if not tp_ok:
                logger.warning(
                    "TP order %s missing for %s -- re-creating",
                    bracket.tp_order_id,
                    product_id,
                )
                await self._recreate_take_profit(bracket)
        elif bracket.status == "monitoring" and bracket.tp_price is not None:
            # No TP order (e.g. extension placement failed due to
            # insufficient funds). Attempt to re-create at current tp_price.
            logger.warning(
                "No TP for %s -- attempting to place at %.4f",
                product_id,
                bracket.tp_price,
            )
            await self._recreate_take_profit(bracket)

    async def _is_order_open(self, order_id: str) -> bool:
        """Check if an order is still open/pending."""
        try:
            order = await self._client.get_order(order_id)
            if order is None:
                return False
            status = order.get("status", "").upper()
            return status in ("OPEN", "PENDING")
        except CoinbaseAPIError as exc:
            logger.warning(
                "Could not verify order %s status: %s -- assuming open",
                order_id,
                exc,
            )
            return True  # Assume open if we can't check (avoid re-creating)

    async def _resolve_pending_soft_stop(self, bracket: RatchetBracket) -> None:
        """Attribute a pending soft stop to the journal on verified flat.

        S2 (GUARDIAN-35): called from _check_bracket_orders when the broker
        reports no position AND the bracket carries soft_stop_pending=True.
        This is the point at which we know the soft-stop market order
        actually closed something -- not just that we submitted one. Reads
        the market order's average fill price for accurate attribution;
        falls back to current_bid/ask/price when the order can't be fetched.
        The remaining-quantity P&L is ADDED to any prior ladder P&L so
        partial-fill ladders journal the full trade P&L.
        """
        product_id = bracket.product_id
        exit_price: float | None = None

        if bracket.soft_stop_order_id is not None:
            try:
                order = await self._client.get_order(bracket.soft_stop_order_id)
            except CoinbaseAPIError as exc:
                logger.warning(
                    "Could not fetch soft-stop fill price for %s (order %s): %s -- "
                    "falling back to last-known price",
                    product_id,
                    bracket.soft_stop_order_id,
                    exc,
                )
                order = None
            if order is not None:
                raw_fill = order.get("average_filled_price")
                if raw_fill is not None:
                    try:
                        parsed = float(str(raw_fill))
                        if parsed > 0:
                            exit_price = parsed
                    except (ValueError, TypeError):
                        exit_price = None

        if exit_price is None:
            exit_price = (
                bracket.current_bid if bracket.side == "LONG" else bracket.current_ask
            ) or bracket.current_price

        if exit_price is not None and bracket.tick_size:
            remaining_pnl = compute_futures_pnl(
                side=bracket.side,
                entry_price=bracket.entry_price,
                exit_price=exit_price,
                tick_size=bracket.tick_size,
                tick_value=bracket.tick_value,
                quantity=bracket.quantity,
            )
            bracket.realized_pnl = (bracket.realized_pnl or 0.0) + remaining_pnl
            logger.info(
                "Soft stop verified flat for %s: exit_price=%.4f qty=%d "
                "remaining_pnl=%.2f accumulated_pnl=%.2f",
                product_id,
                exit_price,
                bracket.quantity,
                remaining_pnl,
                bracket.realized_pnl,
            )
        else:
            logger.warning(
                "Soft stop verified flat for %s but no exit price available -- "
                "journaling without remaining-qty P&L",
                product_id,
            )

        bracket.close_reason = "soft_stop"
        # Clear pending so crash-recovery / future scans don't see stale flags.
        # _close_bracket will persist + remove the bracket; clearing here
        # keeps the in-memory object consistent for the journal write.
        bracket.soft_stop_pending = False
        bracket.soft_stop_order_id = None

        await self._close_bracket(bracket, "soft_stop")

    async def _sl_order_filled(self, order_id: str) -> bool:
        """Check if the disaster stop order reached a terminal FILLED state.

        Phase 3 (GUARDIAN-32): used only when the position is gone on the
        broker to distinguish a disaster-stop fire from other offline-close
        causes (manual close, network race). Conservative: returns False on
        any API error or ambiguous response so we do not falsely attribute
        a manual close to the disaster stop.
        """
        try:
            order = await self._client.get_order(order_id)
        except CoinbaseAPIError as exc:
            logger.warning(
                "Could not check disaster stop %s fill status: %s",
                order_id,
                exc,
            )
            return False
        if order is None:
            return False
        status = str(order.get("status", "")).upper()
        if status != "FILLED":
            return False
        try:
            filled_size = int(float(str(order.get("filled_size", "0"))))
        except (ValueError, TypeError):
            filled_size = 0
        return filled_size > 0

    async def _check_ladder_rungs(self, bracket: RatchetBracket) -> None:
        """Poll each resting TP-ladder rung and record fills.

        For each (rung_idx, order_id) in ``bracket.tp_ladder_orders``:
          - OPEN/PENDING: keep tracked
          - FILLED (or terminal with filled_size > 0): append to
            ``tp_ladder_fills``, decrement ``bracket.quantity``, remove
          - Terminal without fill (CANCELLED/EXPIRED, filled_size == 0):
            remove with WARNING, no fill record

        Rungs are NOT re-placed on loss: if the position is fully drained,
        the normal detect-offline-close path will journal it; if partial,
        the soft stop continues to protect the remaining quantity. The
        position existence check has already fired before this method.
        """
        if not bracket.tp_ladder_orders:
            return

        product_id = bracket.product_id
        still_resting: list[tuple[int, str]] = []
        fills_recorded = 0

        for rung_idx, order_id in bracket.tp_ladder_orders:
            try:
                order = await self._client.get_order(order_id)
            except CoinbaseAPIError as exc:
                logger.warning(
                    "Could not check TP ladder rung %d (%s) for %s: %s -- keeping rung tracked",
                    rung_idx,
                    order_id,
                    product_id,
                    exc,
                )
                still_resting.append((rung_idx, order_id))
                continue

            if order is None:
                logger.warning(
                    "TP ladder rung %d (%s) for %s returned no order data -- removing",
                    rung_idx,
                    order_id,
                    product_id,
                )
                continue

            status = str(order.get("status", "")).upper()
            if status in ("OPEN", "PENDING"):
                still_resting.append((rung_idx, order_id))
                continue

            try:
                filled_size = int(float(str(order.get("filled_size", "0"))))
            except (ValueError, TypeError):
                filled_size = 0
            try:
                fill_price = float(str(order.get("average_filled_price", "0")))
            except (ValueError, TypeError):
                fill_price = 0.0
            fill_ts = order.get("last_fill_time") or datetime.now().isoformat()

            if filled_size > 0:
                bracket.tp_ladder_fills.append(
                    {
                        "rung_idx": rung_idx,
                        "fill_ts": str(fill_ts),
                        "fill_price": fill_price,
                        "qty": filled_size,
                    }
                )
                bracket.quantity = max(0, bracket.quantity - filled_size)
                # Keep managed_quantity in lock-step so the S1a reconciliation
                # invariant (broker_qty >= managed_quantity) survives partial
                # fills. Without this, the first rung fill would leave
                # managed_quantity frozen at the adoption value, and the next
                # startup menu would flag every partial-filled position as
                # mismatched.
                if bracket.managed_quantity is not None:
                    bracket.managed_quantity = max(0, bracket.managed_quantity - filled_size)
                # Accumulate realized P&L from this partial close. If a soft
                # stop later fires on remaining quantity, that path also adds
                # to bracket.realized_pnl (see ratchet_manager._execute_soft_stop).
                if bracket.tick_size and fill_price > 0:
                    rung_pnl = compute_futures_pnl(
                        side=bracket.side,
                        entry_price=bracket.entry_price,
                        exit_price=fill_price,
                        tick_size=bracket.tick_size,
                        tick_value=bracket.tick_value,
                        quantity=filled_size,
                    )
                    bracket.realized_pnl = (bracket.realized_pnl or 0.0) + rung_pnl
                fills_recorded += 1
                logger.warning(
                    "TP LADDER RUNG %d FILLED for %s: qty=%d @ %.4f "
                    "(status=%s, remaining_qty=%d, accumulated_pnl=%s)",
                    rung_idx,
                    product_id,
                    filled_size,
                    fill_price,
                    status,
                    bracket.quantity,
                    bracket.realized_pnl,
                )
            else:
                logger.warning(
                    "TP ladder rung %d (%s) for %s terminal without fill "
                    "(status=%s) -- removing from tracker",
                    rung_idx,
                    order_id,
                    product_id,
                    status,
                )

        bracket.tp_ladder_orders = still_resting

        if fills_recorded > 0:
            # Pre-populate close_reason for the fully-drained case so the
            # journal records the actual cause rather than "closed_while_offline".
            if not bracket.tp_ladder_orders and bracket.quantity == 0:
                bracket.close_reason = "tp_ladder_complete"
            self._tracker.persist()

    async def _adopt_position(self, position_data: dict) -> RatchetBracket | None:
        """Create a RatchetBracket for a newly discovered position.

        Looks up instrument config, discovers existing TP/SL orders,
        and places missing orders.
        """
        product_id = self._extract_product_id(position_data)
        if product_id is None:
            return None

        # Skip positions we already know have no instrument config
        if product_id in self._warned_no_config:
            return None

        # Log raw position data for debugging side/quantity extraction
        logger.info(
            "Adopting position %s -- raw data: side=%r, number_of_contracts=%r, avg_entry_price=%r",
            product_id,
            position_data.get("side"),
            position_data.get("number_of_contracts"),
            position_data.get("avg_entry_price"),
        )

        side = self._extract_side(position_data)
        if side is None:
            logger.warning("Cannot determine side for position %s", product_id)
            return None

        entry_price = self._extract_entry_price(position_data)
        quantity = self._extract_quantity(position_data)

        if entry_price is None or quantity is None or quantity <= 0:
            logger.warning(
                "Cannot adopt position %s: entry_price=%s, quantity=%s",
                product_id,
                entry_price,
                quantity,
            )
            return None

        # Look up instrument config
        instrument = self._resolve_instrument(product_id)
        if instrument is None:
            if product_id not in self._warned_no_config:
                logger.warning(
                    "No instrument config for %s -- cannot adopt position "
                    "(suppressing further warnings for this instrument)",
                    product_id,
                )
                self._warned_no_config.add(product_id)
            return None

        # S1b (GUARDIAN-34): long_term_hold leaves a slice of the broker
        # position unmanaged. `quantity` on the bracket is the managed slice
        # (what orders are sized against, what _execute_soft_stop exits);
        # `broker_observed_quantity_at_adoption` preserves the broker total
        # so add-on detection can compare later. If long_term_hold >= detected
        # there is nothing to manage -- refuse adoption rather than place
        # zero-size orders.
        broker_quantity = quantity
        managed_quantity = broker_quantity - instrument.long_term_hold
        if managed_quantity <= 0:
            logger.error(
                "Cannot adopt %s: long_term_hold=%d >= detected_qty=%d leaves no managed contracts",
                product_id,
                instrument.long_term_hold,
                broker_quantity,
            )
            return None
        quantity = managed_quantity
        if instrument.long_term_hold > 0:
            logger.info(
                "Adopting %s with long_term_hold=%d: managing %d of %d broker contract(s). "
                "FIFO CAVEAT: FCM positions are fungible; any add-on after this "
                "adoption will cause the exchange to close the long-term contracts "
                "first when GUARDIAN exits the managed slice.",
                product_id,
                instrument.long_term_hold,
                managed_quantity,
                broker_quantity,
            )

        ratchet = instrument.ratchet

        # Calculate default TP/SL prices.
        #
        # Phase 3 (GUARDIAN-32): soft stop and broker disaster stop are now
        # decoupled. The soft stop (sl_price) sits at default_sl_ticks from
        # entry; the broker disaster stop (broker_sl_price) sits at
        # default_sl_ticks * disaster_stop_multiplier from entry, outside
        # normal stop-hunt territory. The disaster stop is placed once at
        # adoption and never trails.
        disaster_ticks = instrument.default_sl_ticks * ratchet.disaster_stop_multiplier
        if side == "LONG":
            tp_price = round_to_tick(
                entry_price + (instrument.default_tp_ticks * instrument.tick_size),
                instrument.tick_size,
            )
            sl_price = round_to_tick(
                entry_price - (instrument.default_sl_ticks * instrument.tick_size),
                instrument.tick_size,
            )
            disaster_stop_price = round_to_tick(
                entry_price - (disaster_ticks * instrument.tick_size),
                instrument.tick_size,
            )
        else:
            tp_price = round_to_tick(
                entry_price - (instrument.default_tp_ticks * instrument.tick_size),
                instrument.tick_size,
            )
            sl_price = round_to_tick(
                entry_price + (instrument.default_sl_ticks * instrument.tick_size),
                instrument.tick_size,
            )
            disaster_stop_price = round_to_tick(
                entry_price + (disaster_ticks * instrument.tick_size),
                instrument.tick_size,
            )

        # Try to discover existing TP/SL orders
        existing_tp, existing_sl = await self._discover_orders(
            product_id,
            side,
            entry_price,
        )

        # When a tp_ladder is configured, the scale-out ladder owns the
        # take-profit: rungs rest on the book and fill opportunistically.
        # Without a ladder, a single static TP is placed at entry +/-
        # default_tp_ticks * tick_size.
        ladder_rungs_snapshot: list[dict] | None = None
        use_ladder = ratchet.tp_ladder is not None and existing_tp is None
        if use_ladder:
            ladder_rungs_snapshot = [
                {"ticks": r.ticks, "qty_pct": r.qty_pct} for r in ratchet.tp_ladder
            ]

        # If a pre-existing broker SL was discovered (e.g. GUARDIAN restart
        # mid-position), adopt its price as the disaster stop level. Otherwise
        # use the freshly-computed disaster_stop_price.
        adopted_broker_sl = existing_sl.get("price") if existing_sl else disaster_stop_price

        bracket = RatchetBracket(
            product_id=product_id,
            side=side,
            entry_price=entry_price,
            quantity=quantity,
            managed_quantity=managed_quantity,
            broker_observed_quantity_at_adoption=broker_quantity,
            tp_price=(
                existing_tp.get("price") if existing_tp else (None if use_ladder else tp_price)
            ),
            tp_order_id=existing_tp.get("order_id") if existing_tp else None,
            sl_price=sl_price,
            sl_order_id=existing_sl.get("order_id") if existing_sl else None,
            broker_sl_price=adopted_broker_sl,
            status="monitoring",
            ratchet_step=ratchet.ratchet_step,
            sl_trail_ratio=ratchet.sl_trail_ratio,
            breakeven_threshold=ratchet.breakeven_threshold,
            breakeven_buffer=ratchet.breakeven_buffer,
            max_ratchets=ratchet.max_ratchets,
            sl_slippage_ticks=ratchet.sl_slippage_ticks,
            disaster_stop_multiplier=ratchet.disaster_stop_multiplier,
            tick_size=instrument.tick_size,
            tick_value=instrument.tick_value,
            instrument_name=instrument.display_name,
            tp_ladder_rungs=ladder_rungs_snapshot,
            max_favorable_price=entry_price,
            max_adverse_price=entry_price,
            current_price=entry_price,
        )

        # Place missing orders. A configured tp_ladder takes precedence over
        # the single TP: place rungs sequentially, tolerate per-rung
        # INSUFFICIENT_FUNDS (see FCM margin note in tp_ladder.py).
        if bracket.tp_ladder_rungs and not bracket.tp_ladder_orders and bracket.tp_order_id is None:
            await self._place_tp_ladder(bracket)
        elif bracket.tp_order_id is None:
            bracket.tp_order_id = await self._place_take_profit(bracket)
        if bracket.sl_order_id is None:
            bracket.sl_order_id = await self._place_stop_loss(bracket)

        # Broker disaster stop price already set on bracket; clear it if the
        # placement attempt failed so health check can retry.
        if bracket.sl_order_id is None:
            bracket.broker_sl_price = None

        self._tracker.add_position(bracket)

        if bracket.sl_order_id is None:
            logger.critical(
                "ADOPTED %s WITHOUT STOP-LOSS -- position is UNPROTECTED. "
                "Order health check will attempt recovery.",
                product_id,
            )
        if bracket.tp_order_id is None and not bracket.tp_ladder_orders:
            logger.error(
                "Adopted %s without take-profit order -- order health check will attempt recovery.",
                product_id,
            )

        if bracket.tp_ladder_orders:
            rung_prices = ", ".join(f"r{idx}={oid[:8]}" for idx, oid in bracket.tp_ladder_orders)
            logger.info(
                "Adopted position: %s %s @ %.4f (TP ladder: %d rungs placed [%s], SL=%.4f)",
                product_id,
                side,
                entry_price,
                len(bracket.tp_ladder_orders),
                rung_prices,
                bracket.sl_price or 0,
            )
        else:
            logger.info(
                "Adopted position: %s %s @ %.4f (TP=%.4f, SL=%.4f)",
                product_id,
                side,
                entry_price,
                bracket.tp_price or 0,
                bracket.sl_price or 0,
            )
        return bracket

    async def _discover_orders(
        self,
        product_id: str,
        side: str,
        entry_price: float,
    ) -> tuple[dict | None, dict | None]:
        """Find existing TP and SL orders for a position.

        Heuristic: for a LONG position, a SELL limit above entry is TP,
        a SELL stop below entry is SL. Reversed for SHORT.
        """
        try:
            orders = await self._client.list_open_orders(product_id=product_id)
        except CoinbaseAPIError as exc:
            logger.warning(
                "Could not fetch orders for %s: %s -- "
                "will place new TP/SL (risk of duplicates if orders exist)",
                product_id,
                exc,
            )
            return None, None

        exit_side = "SELL" if side == "LONG" else "BUY"
        tp_match = None
        sl_match = None

        for order in orders:
            order_side = (order.get("side") or "").upper()
            if order_side != exit_side:
                continue

            order_config = order.get("order_configuration", {})
            order_id = order.get("order_id")

            # Check for limit order (potential TP)
            limit_config = order_config.get("limit_limit_gtc", {})
            if limit_config:
                price = self._parse_price(limit_config.get("limit_price"))
                if price is not None:
                    if side == "LONG" and price > entry_price:
                        tp_match = {"order_id": order_id, "price": price}
                    elif side == "SHORT" and price < entry_price:
                        tp_match = {"order_id": order_id, "price": price}

            # Check for stop-limit order (potential SL)
            stop_config = order_config.get("stop_limit_stop_limit_gtc", {})
            if stop_config:
                price = self._parse_price(stop_config.get("stop_price"))
                if price is not None:
                    if side == "LONG" and price < entry_price:
                        sl_match = {"order_id": order_id, "price": price}
                    elif side == "SHORT" and price > entry_price:
                        sl_match = {"order_id": order_id, "price": price}

        return tp_match, sl_match

    async def _detect_offline_closes(self, broker_product_ids: set[str]) -> None:
        """Detect positions that were closed while GUARDIAN was offline.

        If a position is tracked locally but not on the broker, it was
        closed (filled TP/SL, or manually) while we were not running.
        """
        tracked = self._tracker.get_active_positions()
        for bracket in tracked:
            if bracket.product_id not in broker_product_ids:
                logger.info(
                    "Position %s closed while offline -- journaling",
                    bracket.product_id,
                )
                await self._close_bracket(bracket, "closed_while_offline")

    async def _close_bracket(self, bracket: RatchetBracket, reason: str) -> None:
        """Mark a bracket as closed, cancel remaining orders, and journal."""
        if bracket.status == "closed":
            logger.debug("Bracket %s already closed, skipping", bracket.product_id)
            return

        product_id = bracket.product_id

        # Cancel remaining TP, SL, and any resting TP-ladder rungs so they
        # don't linger. FCM has no reduce_only support, so an unexpected fill
        # on a surviving rung after position close would OPEN a reversed
        # position -- these cancellations are a safety seam, not cleanup.
        orders_to_cancel: list[tuple[str, str]] = []
        if bracket.tp_order_id is not None:
            orders_to_cancel.append(("TP", bracket.tp_order_id))
        if bracket.sl_order_id is not None:
            orders_to_cancel.append(("SL", bracket.sl_order_id))
        for rung_idx, order_id in bracket.tp_ladder_orders:
            orders_to_cancel.append((f"TP-rung-{rung_idx}", order_id))
        for label, order_id in orders_to_cancel:
            try:
                result = await self._client.cancel_order(order_id)
                if result:
                    logger.info(
                        "Cancelled orphaned %s order %s for %s",
                        label,
                        order_id,
                        product_id,
                    )
                else:
                    logger.critical(
                        "Cancel %s order %s for %s returned failure -- "
                        "order may still be LIVE on exchange. Manual check required.",
                        label,
                        order_id,
                        product_id,
                    )
            except CoinbaseAPIError as exc:
                error_str = str(exc).lower()
                if "not found" in error_str or "already" in error_str:
                    logger.debug(
                        "%s order %s for %s already cancelled/filled",
                        label,
                        order_id,
                        product_id,
                    )
                else:
                    logger.critical(
                        "Failed to cancel %s order %s for %s: %s -- "
                        "order may still be LIVE on exchange. Manual check required.",
                        label,
                        order_id,
                        product_id,
                        exc,
                    )
        # After cancellation loop, clear tracked rungs regardless of outcome:
        # surviving rungs are flagged above at CRITICAL; keeping them in the
        # tracker would prompt the health check to attempt fill-detection on
        # orders we've already tried to kill.
        bracket.tp_ladder_orders = []

        now = datetime.now()
        effective_reason = bracket.close_reason or reason
        bracket.status = "closed"
        bracket.closed_at = now
        bracket.close_reason = effective_reason

        # Compute realized_pnl if not already set (e.g. closed_while_offline)
        pnl = bracket.realized_pnl
        if pnl is None and bracket.current_price is not None and bracket.tick_size:
            pnl = compute_futures_pnl(
                side=bracket.side,
                entry_price=bracket.entry_price,
                exit_price=bracket.current_price,
                tick_size=bracket.tick_size,
                tick_value=bracket.tick_value,
                quantity=bracket.quantity,
            )

        trade = CompletedFuturesTrade(
            product_id=bracket.product_id,
            side=bracket.side,
            entry_price=bracket.entry_price,
            exit_price=bracket.current_price,
            quantity=bracket.quantity,
            instrument_name=bracket.instrument_name,
            realized_pnl=pnl,
            close_reason=effective_reason,
            ratchet_count=bracket.ratchet_count,
            hold_duration_seconds=(now - bracket.created_at).total_seconds(),
            entry_time=bracket.created_at,
            exit_time=now,
            max_favorable_price=bracket.max_favorable_price,
            max_adverse_price=bracket.max_adverse_price,
            final_sl_price=bracket.sl_price,
            final_tp_price=bracket.tp_price,
            tick_size=bracket.tick_size,
            tick_value=bracket.tick_value,
            tp_ladder_fills=list(bracket.tp_ladder_fills),
        )
        self._completed_trades.append(trade)
        self._persist_journal()

        self._tracker.remove_position(bracket.product_id)
        self._closed_product_ids.add(bracket.product_id)
        # Reset the add-on warning flag so a re-adoption can warn again on
        # the first add-on after that new bracket.
        self._addon_warned_ids.discard(bracket.product_id)
        # Notify RatchetManager so its per-position state (_soft_stop_fired,
        # _sl_in_flight) is cleared. Without this cleanup, a new position
        # with the same product_id inherits blocked dispatch.
        if self._on_position_closed is not None:
            try:
                self._on_position_closed(bracket.product_id)
            except Exception:
                logger.exception(
                    "on_position_closed callback failed for %s (non-fatal)",
                    bracket.product_id,
                )
        logger.info(
            "Closed %s: reason=%s, ratchets=%d, P&L=%s",
            bracket.product_id,
            effective_reason,
            bracket.ratchet_count,
            pnl,
        )

    def _persist_journal(self) -> None:
        """Persist completed trades to JSONL with atomic write."""
        if not self._journal_path:
            return
        tmp_path = Path(str(self._journal_path) + ".tmp")
        try:
            self._journal_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w") as f:
                for t in self._completed_trades:
                    f.write(json.dumps(t.to_dict()) + "\n")
            os.replace(tmp_path, self._journal_path)
        except OSError:
            logger.exception("Failed to persist trade journal to %s", self._journal_path)

    def _load_journal(self) -> None:
        """Reload completed trades from JSONL (one JSON object per line)."""
        if not self._journal_path or not self._journal_path.exists():
            return
        try:
            with open(self._journal_path) as f:
                lines = f.readlines()
        except OSError:
            logger.exception("Failed to read trade journal from %s", self._journal_path)
            return

        loaded = 0
        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                self._completed_trades.append(CompletedFuturesTrade.from_dict(entry))
                loaded += 1
            except (json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
                logger.error(
                    "Skipping corrupt journal entry %d in %s: %r",
                    i,
                    self._journal_path,
                    exc,
                )
        logger.info("Loaded %d/%d trades from journal", loaded, len(lines))

    # --- Order placement helpers ---

    async def _place_take_profit(self, bracket: RatchetBracket) -> str | None:
        """Place a limit GTC take-profit order."""
        if bracket.tp_price is None:
            return None
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"
        try:
            order_id = await self._client.create_limit_order(
                product_id=bracket.product_id,
                side=exit_side,
                size=str(bracket.quantity),
                price=str(bracket.tp_price),
            )
            logger.info(
                "Placed TP for %s: %s @ %.4f (order %s)",
                bracket.product_id,
                exit_side,
                bracket.tp_price,
                order_id,
            )
            return order_id
        except CoinbaseAPIError as exc:
            logger.error("Failed to place TP for %s: %s", bracket.product_id, exc)
            return None

    async def _place_tp_ladder(self, bracket: RatchetBracket) -> None:
        """Place a TP scale-out ladder sequentially on the book.

        Uses TPLadder.plan() to allocate qty across rungs, then submits each
        rung as an independent limit GTC order. Tolerates per-rung failure
        (INSUFFICIENT_FUNDS under FCM margin pressure is common and must
        not abort rungs already placed). Successful placements are appended
        to bracket.tp_ladder_orders as (rung_idx, order_id) tuples.

        Balance telemetry is logged before the first rung and after each
        successful placement so operators can empirically characterise FCM
        margin draw against live multi-rung ladders.
        """
        if not bracket.tp_ladder_rungs:
            return
        try:
            rungs = [TPLadderRung(**d) for d in bracket.tp_ladder_rungs]
            ladder = TPLadder(rungs, tick_size=bracket.tick_size)
            planned = ladder.plan(
                entry_price=bracket.entry_price,
                side=bracket.side,
                total_qty=bracket.quantity,
            )
        except (ValueError, TypeError):
            logger.exception(
                "Failed to build TP ladder for %s -- skipping ladder placement",
                bracket.product_id,
            )
            return

        if not planned:
            logger.warning(
                "TP ladder for %s produced no rungs (qty=%d) -- skipping",
                bracket.product_id,
                bracket.quantity,
            )
            return

        exit_side = "SELL" if bracket.side == "LONG" else "BUY"

        # Log pre-placement balance for FCM margin calibration. Failures here
        # are non-fatal; we still attempt the ladder placement.
        try:
            pre_balance = await self._client.get_balance_summary()
            logger.info(
                "TP LADDER PRE-PLACEMENT BALANCE for %s: %s",
                bracket.product_id,
                pre_balance,
            )
        except CoinbaseAPIError as exc:
            logger.warning(
                "Could not fetch pre-placement balance for %s: %s",
                bracket.product_id,
                exc,
            )

        for rung in planned:
            try:
                order_id = await self._client.create_limit_order(
                    product_id=bracket.product_id,
                    side=exit_side,
                    size=str(rung.qty),
                    price=str(rung.price),
                )
                bracket.tp_ladder_orders.append((rung.rung_idx, order_id))
                logger.info(
                    "Placed TP ladder rung %d for %s: %s %d @ %.4f (order %s)",
                    rung.rung_idx,
                    bracket.product_id,
                    exit_side,
                    rung.qty,
                    rung.price,
                    order_id,
                )
                # Per-rung margin snapshot: FCM's margin formula for
                # multiple resting limits is undocumented; this gives us
                # empirical data for future tuning.
                try:
                    post_balance = await self._client.get_balance_summary()
                    logger.info(
                        "TP LADDER POST-RUNG-%d BALANCE for %s: %s",
                        rung.rung_idx,
                        bracket.product_id,
                        post_balance,
                    )
                except CoinbaseAPIError as balance_exc:
                    logger.warning(
                        "Could not fetch post-rung-%d balance for %s: %s",
                        rung.rung_idx,
                        bracket.product_id,
                        balance_exc,
                    )
            except CoinbaseAPIError as exc:
                # INSUFFICIENT_FUNDS or any per-rung failure must NOT abort
                # the rungs already placed -- partial ladder protection is
                # strictly better than no protection.
                logger.error(
                    "Failed to place TP ladder rung %d for %s (qty=%d @ %.4f): %s -- "
                    "continuing with remaining rungs",
                    rung.rung_idx,
                    bracket.product_id,
                    rung.qty,
                    rung.price,
                    exc,
                )

        if not bracket.tp_ladder_orders:
            logger.critical(
                "TP LADDER FAILED COMPLETELY for %s -- no rungs placed. "
                "Position has no take-profit protection. Health check will "
                "attempt recovery.",
                bracket.product_id,
            )

    async def _place_stop_loss(self, bracket: RatchetBracket) -> str | None:
        """Place the broker disaster stop (stop-limit GTC).

        Phase 3 (GUARDIAN-32): this is the wide catastrophic-protection stop
        placed at ``broker_sl_price`` (= entry +/- default_sl_ticks *
        disaster_stop_multiplier). It is placed once at adoption and never
        trailed. Primary exit is the soft stop in RatchetManager, which
        ratchets on ``sl_price`` in memory and fires as a client-side market
        order. The broker stop only fires if GUARDIAN crashes or the network
        fails. ``sl_slippage_ticks`` sets the gap between the stop trigger and
        its limit price so the stop-limit still fills on thin books.
        """
        if bracket.broker_sl_price is None:
            return None
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"
        slippage = bracket.sl_slippage_ticks * bracket.tick_size
        if exit_side == "SELL":
            limit_price = round_to_tick(bracket.broker_sl_price - slippage, bracket.tick_size)
        else:
            limit_price = round_to_tick(bracket.broker_sl_price + slippage, bracket.tick_size)
        try:
            order_id = await self._client.create_stop_limit_order(
                product_id=bracket.product_id,
                side=exit_side,
                size=str(bracket.quantity),
                stop_price=str(bracket.broker_sl_price),
                limit_price=str(limit_price),
            )
            logger.info(
                "Placed disaster SL for %s: %s stop @ %.4f (order %s)",
                bracket.product_id,
                exit_side,
                bracket.broker_sl_price,
                order_id,
            )
            return order_id
        except CoinbaseAPIError as exc:
            logger.error("Failed to place disaster SL for %s: %s", bracket.product_id, exc)
            return None

    async def _recreate_stop_loss(self, bracket: RatchetBracket) -> None:
        """Re-create a missing disaster stop order at the original level.

        Phase 3: the disaster stop never moves, so recovery always targets
        the original ``broker_sl_price`` computed at adoption.
        """
        if bracket.broker_sl_price is None:
            # No disaster level recorded (e.g. initial placement failed at
            # adoption). Recompute from entry + multiplier.
            bracket.broker_sl_price = self._compute_disaster_stop_price(bracket)
        new_id = await self._place_stop_loss(bracket)
        if new_id:
            bracket.sl_order_id = new_id
            self._tracker.persist()
        else:
            logger.critical(
                "FAILED to re-create disaster SL for %s -- position has no broker-side safety net",
                bracket.product_id,
            )

    @staticmethod
    def _compute_disaster_stop_price(bracket: RatchetBracket) -> float:
        """Fallback recomputation of the disaster stop price from bracket state."""
        # Infer default_sl_ticks from the initial sl_price (set at adoption).
        # sl_price at adoption was entry +/- default_sl_ticks * tick_size.
        if bracket.sl_price is None or bracket.tick_size <= 0:
            return bracket.entry_price
        if bracket.side == "LONG":
            default_sl_ticks = (bracket.entry_price - bracket.sl_price) / bracket.tick_size
            return round_to_tick(
                bracket.entry_price
                - (default_sl_ticks * bracket.disaster_stop_multiplier * bracket.tick_size),
                bracket.tick_size,
            )
        else:
            default_sl_ticks = (bracket.sl_price - bracket.entry_price) / bracket.tick_size
            return round_to_tick(
                bracket.entry_price
                + (default_sl_ticks * bracket.disaster_stop_multiplier * bracket.tick_size),
                bracket.tick_size,
            )

    async def _recreate_take_profit(self, bracket: RatchetBracket) -> None:
        """Re-create a missing TP order."""
        new_id = await self._place_take_profit(bracket)
        if new_id:
            bracket.tp_order_id = new_id
            self._tracker.persist()
        else:
            logger.error(
                "Failed to re-create TP for %s -- will retry next health check",
                bracket.product_id,
            )

    def _mark_diverged_brackets(self, broker_positions_raw: list[dict]) -> None:
        """S3 (GUARDIAN-35): flag brackets whose broker counterpart violates
        the S1a invariant, transition them to status="diverged", and fire
        the on_position_diverged hook.

        Runs at the top of every detect_positions() call, before adoption
        or resume-monitoring. A bracket already in status="diverged" is
        silently skipped by detect_mismatches() so the hook fires once per
        divergence event, not every scan.

        The hook runs under a broad except so a buggy notifier (e.g. a
        Telegram send timing out under Phase 8a) cannot abort the scan
        loop. The bracket transition + persist still lands even if the
        hook raises.
        """
        # Late import: startup_reconciler imports PositionDetector for its
        # static _extract_* helpers, so importing at module load would
        # create a cycle. Doing it here keeps the module graph acyclic.
        from guardian.coinbase.startup_reconciler import detect_mismatches

        mismatches = detect_mismatches(self._tracker, broker_positions_raw)
        if not mismatches:
            return

        now = datetime.now()
        for bracket, reason in mismatches:
            bracket.status = "diverged"
            bracket.diverged_at = now
            bracket.diverged_reason = reason
            logger.critical(
                "DIVERGENCE DETECTED for %s: %s. Halting all management "
                "(ratchet, soft-stop, health-check) until operator resolves "
                "via S1a startup menu on next restart.",
                bracket.product_id,
                reason,
            )
            if self._on_position_diverged is not None:
                try:
                    self._on_position_diverged(bracket, reason)
                except Exception:
                    logger.exception(
                        "on_position_diverged hook raised for %s (non-fatal, "
                        "bracket still transitioned to diverged)",
                        bracket.product_id,
                    )
        # Persist the state change so a crash between scans doesn't lose
        # the divergence record.
        self._tracker.persist()

    def _check_for_addon(self, position_data: dict, bracket: RatchetBracket) -> None:
        """Warn once per bracket lifetime when an add-on is detected under
        active long_term_hold.

        FCM positions are fungible: the exchange has no sub-lot identity, so
        when GUARDIAN submits the exit for its managed_quantity slice, the
        exchange fills it against the oldest contracts first. If the operator
        added contracts after adoption while long_term_hold > 0, those new
        contracts sit on top but GUARDIAN's exit will still consume the
        long-term contracts underneath. The operator is usually unaware of
        this ordering; the WARNING makes it visible.

        One-shot per (bracket, detector lifetime). Cleared in _close_bracket.
        """
        product_id = bracket.product_id
        # S3 (GUARDIAN-35): diverged brackets bypass add-on detection since
        # broker_qty vs observed_at_adoption is already meaningless -- the
        # bracket's side/quantity fields are no longer trusted to describe
        # what the broker holds.
        if bracket.status == "diverged":
            return
        if product_id in self._addon_warned_ids:
            return
        instrument = self._resolve_instrument(product_id)
        if instrument is None or instrument.long_term_hold <= 0:
            return
        broker_qty = self._extract_quantity(position_data)
        observed = bracket.broker_observed_quantity_at_adoption
        if broker_qty is None or observed is None:
            return
        if broker_qty <= observed:
            return
        self._addon_warned_ids.add(product_id)
        logger.warning(
            "ADD-ON DETECTED on %s: broker qty grew %d -> %d since adoption "
            "(long_term_hold=%d, managed_quantity=%d). FCM positions are fungible; "
            "when GUARDIAN exits the managed slice, the exchange will FIFO-close "
            "the long-term contracts first. If this was unintentional, reduce "
            "broker qty or clear long_term_hold before the next exit.",
            product_id,
            observed,
            broker_qty,
            instrument.long_term_hold,
            bracket.managed_quantity or 0,
        )

    # --- Data extraction helpers ---

    def _resolve_instrument(self, product_id: str) -> InstrumentConfig | None:
        """Look up instrument config by product_id prefix.

        Product IDs like 'CL-28MAR26-CDE' map to instrument key 'CL'.
        'BTC-PERP' maps to 'BTC-PERP' directly.
        """
        # Try exact match first
        if product_id in self._config.instruments:
            return self._config.instruments[product_id]

        # Try prefix match (e.g. "CL-28MAR26-CDE" -> "CL")
        prefix = product_id.split("-")[0]
        if prefix in self._config.instruments:
            return self._config.instruments[prefix]

        # Try two-part prefix for perpetuals (e.g. "BTC-PERP" -> "BTC-PERP")
        parts = product_id.split("-")
        if len(parts) >= 2:
            two_part = f"{parts[0]}-{parts[1]}"
            if two_part in self._config.instruments:
                return self._config.instruments[two_part]

        return None

    @staticmethod
    def _extract_product_id(position: dict) -> str | None:
        """Extract product_id from a position dict."""
        return position.get("product_id") or position.get("symbol")

    @staticmethod
    def _extract_side(position: dict) -> str | None:
        """Extract side (LONG/SHORT) from a position dict.

        Handles multiple formats: plain string ("LONG"), Coinbase SDK enum
        strings ("FUTURES_POSITION_SIDE_LONG"), and quantity sign fallback.
        """
        raw_side = str(position.get("side", "")).upper()

        # Direct match
        if raw_side in ("LONG", "SHORT"):
            return raw_side

        # Coinbase SDK enum-style: "FUTURES_POSITION_SIDE_LONG" etc.
        if "LONG" in raw_side:
            return "LONG"
        if "SHORT" in raw_side:
            return "SHORT"

        # Quantity sign fallback (Coinbase number_of_contracts is unsigned,
        # so this only works if the API provides signed quantities)
        qty = position.get("number_of_contracts") or position.get("size", "0")
        try:
            qty_val = float(str(qty))
            if qty_val < 0:
                return "SHORT"
            elif qty_val > 0:
                # WARNING: Coinbase returns unsigned quantities, so positive
                # does NOT reliably mean LONG. Only trust negative = SHORT.
                logger.warning(
                    "Side detection fell through to unsigned quantity for %s "
                    "(raw side=%r, qty=%s) -- defaulting to LONG but this may "
                    "be wrong. Raw position data: %s",
                    position.get("product_id", "unknown"),
                    position.get("side"),
                    qty,
                    position,
                )
                return "LONG"
        except (ValueError, TypeError):
            pass
        return None

    @staticmethod
    def _extract_entry_price(position: dict) -> float | None:
        """Extract entry/average price from a position dict."""
        for key in ("avg_entry_price", "entry_price", "average_price", "cost_basis"):
            val = position.get(key)
            if val is not None:
                try:
                    return float(str(val))
                except (ValueError, TypeError):
                    continue
        return None

    @staticmethod
    def _extract_quantity(position: dict) -> int | None:
        """Extract position quantity (always positive)."""
        for key in ("number_of_contracts", "size", "quantity"):
            val = position.get(key)
            if val is not None:
                try:
                    return abs(int(float(str(val))))
                except (ValueError, TypeError):
                    continue
        return None

    @staticmethod
    def _parse_price(value) -> float | None:
        """Parse a price value from order data."""
        if value is None:
            return None
        try:
            return float(str(value))
        except (ValueError, TypeError):
            return None
