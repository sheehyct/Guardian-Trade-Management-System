"""
Trailing stop manager for GUARDIAN Phase 3.

Monitors active positions and transitions from static OCO brackets to
client-side trailing stops when MFE reaches the activation threshold.
Tradier does not support native trailing stops for options, so GUARDIAN
manages the ratchet: cancel old stop, place new stop at a higher price.

Called synchronously from PriceMonitor._on_prices() after MFE/MAE updates.
Async order work (cancel/place) is dispatched via asyncio.create_task().
"""

import asyncio
import logging
from datetime import datetime

from guardian.exit_manager import ExitBracket
from guardian.tradier_client import TradierAPIError

logger = logging.getLogger("guardian.trailing")


class TrailingStopManager:
    """Manages trailing stop activation and ratcheting for active positions."""

    def __init__(self, tradier_client, position_tracker, account_monitor=None,
                 dry_run: bool = False):
        self._client = tradier_client
        self._tracker = position_tracker
        self._monitor = account_monitor
        self._dry_run = dry_run
        self._pending_tasks: set[asyncio.Task] = set()
        self._in_flight: set[str] = set()  # Symbols with active async operations

    def set_monitor(self, monitor) -> None:
        """Set the AccountMonitor reference (for registering order IDs)."""
        self._monitor = monitor

    def evaluate(self, bracket: ExitBracket) -> None:
        """Check if a bracket should activate or update its trailing stop.

        Called synchronously from PriceMonitor._on_prices(). Dispatches
        async order work via create_task when action is needed.
        """
        # Skip brackets without trailing config
        if bracket.trailing_activation_pct is None or bracket.trailing_distance_pct is None:
            return

        # Skip brackets that aren't in a trailable state
        if bracket.status not in ("active", "trailing"):
            return

        if not bracket.trailing_stop_active:
            self._check_activation(bracket)
        else:
            self._check_ratchet(bracket)

    def _task_done(self, task: asyncio.Task) -> None:
        """Handle completed async tasks: log unhandled exceptions, clear in-flight."""
        self._pending_tasks.discard(task)
        # Extract symbol from task name (e.g. "trailing-activate-SPY260301C00610000")
        name = task.get_name()
        parts = name.rsplit("-", 1)
        if len(parts) == 2:
            self._in_flight.discard(parts[1])

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Trailing stop task '%s' failed with unhandled exception: %r",
                name, exc,
            )

    def _check_activation(self, bracket: ExitBracket) -> None:
        """Check if MFE has crossed the activation threshold."""
        if bracket.mfe_pct is None or bracket.trailing_activation_pct is None:
            return

        if bracket.position_symbol in self._in_flight:
            return

        if bracket.mfe_pct >= bracket.trailing_activation_pct:
            logger.info(
                "TRAILING STOP ACTIVATION: %s MFE=%.1f%% >= threshold=%.1f%%",
                bracket.position_symbol,
                bracket.mfe_pct * 100,
                bracket.trailing_activation_pct * 100,
            )
            self._in_flight.add(bracket.position_symbol)
            task = asyncio.create_task(
                self._activate_trailing(bracket),
                name=f"trailing-activate-{bracket.position_symbol}",
            )
            self._pending_tasks.add(task)
            task.add_done_callback(self._task_done)

    def _check_ratchet(self, bracket: ExitBracket) -> None:
        """Check if the trailing stop should ratchet up."""
        if bracket.mfe_price is None or bracket.trailing_distance_pct is None:
            return
        if bracket.trailing_stop_price is None:
            return

        if bracket.position_symbol in self._in_flight:
            return

        new_stop = round(bracket.mfe_price * (1 - bracket.trailing_distance_pct), 2)

        if new_stop > bracket.trailing_stop_price:
            logger.info(
                "TRAILING STOP RATCHET: %s stop $%.2f -> $%.2f (MFE=$%.2f)",
                bracket.position_symbol,
                bracket.trailing_stop_price,
                new_stop,
                bracket.mfe_price,
            )
            self._in_flight.add(bracket.position_symbol)
            task = asyncio.create_task(
                self._replace_stop_order(bracket, new_stop),
                name=f"trailing-ratchet-{bracket.position_symbol}",
            )
            self._pending_tasks.add(task)
            task.add_done_callback(self._task_done)

    async def _activate_trailing(self, bracket: ExitBracket) -> None:
        """Cancel OCO legs and place initial trailing stop order.

        If OCO cancellation fails, abort -- keep the static bracket as a
        safer fallback than leaving the position unprotected.
        """
        symbol = bracket.position_symbol

        # Phase 1: Cancel both OCO legs
        for label, order_id in [("profit", bracket.profit_order_id),
                                ("stop", bracket.stop_order_id)]:
            if order_id is None:
                continue
            try:
                await self._client.cancel_order(order_id)
                logger.info(
                    "Cancelled OCO %s leg #%s for %s", label, order_id, symbol
                )
            except TradierAPIError as exc:
                if exc.status_code == 400:
                    pass  # Already filled/cancelled
                else:
                    logger.error(
                        "Failed to cancel OCO %s leg #%s for %s (%s) -- "
                        "ABORTING trailing activation (keeping static bracket)",
                        label, order_id, symbol, exc,
                    )
                    return
            except Exception as exc:
                logger.error(
                    "Failed to cancel OCO %s leg #%s for %s (%r) -- "
                    "ABORTING trailing activation (keeping static bracket)",
                    label, order_id, symbol, exc,
                )
                return

        # Phase 2: Calculate initial trailing stop price
        # Re-read mfe_price -- it may have changed during the cancel awaits
        mfe = bracket.mfe_price
        if mfe is None:
            mfe = bracket.entry_price
        initial_stop = round(
            mfe * (1 - bracket.trailing_distance_pct), 2
        )
        # Never set trailing stop below original stop loss
        initial_stop = max(initial_stop, bracket.stop_loss_price)

        # Phase 3: Place trailing stop order
        try:
            response = await self._client.place_stop_order(
                option_symbol=symbol,
                quantity=bracket.entry_quantity,
                stop_price=initial_stop,
            )
            order_id = response.get("order", {}).get("id")
            if self._dry_run:
                order_id = order_id or 0
        except Exception:
            logger.critical(
                "TRAILING STOP PLACEMENT FAILED for %s -- "
                "position has NO exit orders after OCO cancel. "
                "Recovery required on next restart.",
                symbol,
                exc_info=True,
            )
            # Still mark as trailing so recovery can detect it
            bracket.trailing_stop_active = True
            bracket.status = "trailing"
            bracket.trailing_activated_at = datetime.now()
            self._tracker.persist()
            return

        # Phase 4: Update bracket state
        bracket.trailing_stop_active = True
        bracket.trailing_stop_price = initial_stop
        bracket.trailing_stop_order_id = order_id
        bracket.trailing_activated_at = datetime.now()
        bracket.status = "trailing"

        # Register the new order ID with AccountMonitor
        if self._monitor and order_id:
            self._monitor.register_managed_order(order_id)

        self._tracker.persist()

        logger.info(
            "TRAILING STOP ACTIVE for %s: stop=$%.2f (order #%s), "
            "MFE=$%.2f, distance=%.0f%%",
            symbol, initial_stop, order_id,
            bracket.mfe_price,
            bracket.trailing_distance_pct * 100,
        )

    async def _replace_stop_order(self, bracket: ExitBracket,
                                  new_stop: float) -> None:
        """Cancel the current trailing stop and place a new one at a higher price."""
        symbol = bracket.position_symbol
        old_order_id = bracket.trailing_stop_order_id

        # Phase 1: Cancel old stop
        if old_order_id is not None:
            try:
                await self._client.cancel_order(old_order_id)
            except TradierAPIError as exc:
                if exc.status_code == 400:
                    pass  # Already filled/cancelled
                else:
                    logger.error(
                        "Failed to cancel trailing stop #%s for %s (%s) -- "
                        "keeping current stop level",
                        old_order_id, symbol, exc,
                    )
                    return
            except Exception as exc:
                logger.error(
                    "Failed to cancel trailing stop #%s for %s (%r) -- "
                    "keeping current stop level",
                    old_order_id, symbol, exc,
                )
                return

        # Phase 2: Place new stop at higher level
        try:
            response = await self._client.place_stop_order(
                option_symbol=symbol,
                quantity=bracket.entry_quantity,
                stop_price=new_stop,
            )
            new_order_id = response.get("order", {}).get("id")
            if self._dry_run:
                new_order_id = new_order_id or 0
        except Exception:
            logger.critical(
                "TRAILING STOP REPLACEMENT FAILED for %s -- "
                "old stop #%s cancelled but new stop at $%.2f not placed. "
                "Position may be UNPROTECTED.",
                symbol, old_order_id, new_stop,
                exc_info=True,
            )
            # Clear stale order ID so system knows there is no active stop
            bracket.trailing_stop_order_id = None
            bracket.trailing_stop_price = None
            self._tracker.persist()
            return

        # Phase 3: Update state
        bracket.trailing_stop_price = new_stop
        bracket.trailing_stop_order_id = new_order_id

        if self._monitor and new_order_id:
            self._monitor.register_managed_order(new_order_id)

        self._tracker.persist()

        logger.info(
            "Trailing stop updated for %s: $%.2f (order #%s)",
            symbol, new_stop, new_order_id,
        )
