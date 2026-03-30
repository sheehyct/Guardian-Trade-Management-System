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
from datetime import datetime
from pathlib import Path

from guardian.coinbase.client import CoinbaseAPIError, CoinbaseClient
from guardian.coinbase.config import CoinbaseGuardianConfig, InstrumentConfig
from guardian.coinbase.models import CompletedFuturesTrade, RatchetBracket, round_to_tick
from guardian.coinbase.position_tracker import CoinbasePositionTracker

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
    ):
        self._client = client
        self._tracker = tracker
        self._config = config
        self._journal_path = config.trade_journal_path
        self._completed_trades: list[CompletedFuturesTrade] = []
        self._sl_in_flight = sl_in_flight or set()
        self._closed_product_ids: set[str] = set()
        self._warned_no_config: set[str] = set()  # suppress repeated warnings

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

    async def detect_positions(self) -> list[RatchetBracket]:
        """Full reconciliation: fetch broker positions, reconcile with state.

        Returns list of newly adopted brackets (positions not previously tracked).
        """
        try:
            broker_positions = await self._client.list_positions()
        except CoinbaseAPIError as exc:
            logger.error("Failed to fetch positions from Coinbase: %s", exc)
            return []

        broker_ids = set()
        new_brackets = []

        for pos in broker_positions:
            product_id = self._extract_product_id(pos)
            if product_id is None:
                continue
            broker_ids.add(product_id)

            existing = self._tracker.get_position(product_id)
            if existing is not None:
                # Already tracked -- resume monitoring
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
            # Position closed on broker -- journal it
            await self._close_bracket(bracket, "closed_while_offline")
            return

        # Check SL order
        if bracket.sl_order_id is not None:
            sl_ok = await self._is_order_open(bracket.sl_order_id)
            if not sl_ok:
                logger.warning(
                    "SL order %s missing for %s -- re-creating",
                    bracket.sl_order_id, product_id,
                )
                await self._recreate_stop_loss(bracket)

        # Check TP order
        if bracket.tp_order_id is not None:
            tp_ok = await self._is_order_open(bracket.tp_order_id)
            if not tp_ok:
                logger.warning(
                    "TP order %s missing for %s -- re-creating",
                    bracket.tp_order_id, product_id,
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
                order_id, exc,
            )
            return True  # Assume open if we can't check (avoid re-creating)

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
            "Adopting position %s -- raw data: side=%r, "
            "number_of_contracts=%r, avg_entry_price=%r",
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
                product_id, entry_price, quantity,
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

        ratchet = instrument.ratchet

        # Calculate default TP/SL prices
        if side == "LONG":
            tp_price = round_to_tick(
                entry_price + (instrument.default_tp_ticks * instrument.tick_size),
                instrument.tick_size,
            )
            sl_price = round_to_tick(
                entry_price - (instrument.default_sl_ticks * instrument.tick_size),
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

        # Try to discover existing TP/SL orders
        existing_tp, existing_sl = await self._discover_orders(
            product_id, side, entry_price,
        )

        bracket = RatchetBracket(
            product_id=product_id,
            side=side,
            entry_price=entry_price,
            quantity=quantity,
            tp_price=existing_tp.get("price") if existing_tp else tp_price,
            tp_order_id=existing_tp.get("order_id") if existing_tp else None,
            sl_price=existing_sl.get("price") if existing_sl else sl_price,
            sl_order_id=existing_sl.get("order_id") if existing_sl else None,
            status="monitoring",
            ratchet_step=ratchet.ratchet_step,
            sl_trail_ratio=ratchet.sl_trail_ratio,
            breakeven_threshold=ratchet.breakeven_threshold,
            breakeven_buffer=ratchet.breakeven_buffer,
            extend_tp=ratchet.extend_tp,
            tp_extension_ratio=ratchet.tp_extension_ratio,
            max_ratchets=ratchet.max_ratchets,
            sl_slippage_ticks=ratchet.sl_slippage_ticks,
            tick_size=instrument.tick_size,
            tick_value=instrument.tick_value,
            instrument_name=instrument.display_name,
            max_favorable_price=entry_price,
            max_adverse_price=entry_price,
            current_price=entry_price,
        )

        # Place missing orders
        if bracket.tp_order_id is None:
            bracket.tp_order_id = await self._place_take_profit(bracket)
        if bracket.sl_order_id is None:
            bracket.sl_order_id = await self._place_stop_loss(bracket)

        # Track where the broker stop-limit actually sits
        if bracket.sl_order_id is not None:
            bracket.broker_sl_price = bracket.sl_price

        self._tracker.add_position(bracket)

        if bracket.sl_order_id is None:
            logger.critical(
                "ADOPTED %s WITHOUT STOP-LOSS -- position is UNPROTECTED. "
                "Order health check will attempt recovery.",
                product_id,
            )
        if bracket.tp_order_id is None:
            logger.error(
                "Adopted %s without take-profit order -- "
                "order health check will attempt recovery.",
                product_id,
            )

        logger.info(
            "Adopted position: %s %s @ %.4f (TP=%.4f, SL=%.4f)",
            product_id, side, entry_price,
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
                product_id, exc,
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

        # Cancel remaining TP and SL orders so they don't linger
        for label, order_id in [("TP", bracket.tp_order_id), ("SL", bracket.sl_order_id)]:
            if order_id is None:
                continue
            try:
                result = await self._client.cancel_order(order_id)
                if result:
                    logger.info(
                        "Cancelled orphaned %s order %s for %s",
                        label, order_id, product_id,
                    )
                else:
                    logger.critical(
                        "Cancel %s order %s for %s returned failure -- "
                        "order may still be LIVE on exchange. Manual check required.",
                        label, order_id, product_id,
                    )
            except CoinbaseAPIError as exc:
                error_str = str(exc).lower()
                if "not found" in error_str or "already" in error_str:
                    logger.debug(
                        "%s order %s for %s already cancelled/filled",
                        label, order_id, product_id,
                    )
                else:
                    logger.critical(
                        "Failed to cancel %s order %s for %s: %s -- "
                        "order may still be LIVE on exchange. Manual check required.",
                        label, order_id, product_id, exc,
                    )

        now = datetime.now()
        bracket.status = "closed"
        bracket.closed_at = now
        bracket.close_reason = reason

        trade = CompletedFuturesTrade(
            product_id=bracket.product_id,
            side=bracket.side,
            entry_price=bracket.entry_price,
            exit_price=bracket.current_price,
            quantity=bracket.quantity,
            instrument_name=bracket.instrument_name,
            realized_pnl=bracket.realized_pnl,
            close_reason=reason,
            ratchet_count=bracket.ratchet_count,
            hold_duration_seconds=(now - bracket.created_at).total_seconds(),
            entry_time=bracket.created_at,
            exit_time=now,
            max_favorable_price=bracket.max_favorable_price,
            max_adverse_price=bracket.max_adverse_price,
            final_sl_price=bracket.sl_price,
            final_tp_price=bracket.tp_price,
        )
        self._completed_trades.append(trade)
        self._persist_journal()

        self._tracker.remove_position(bracket.product_id)
        self._closed_product_ids.add(bracket.product_id)
        logger.info(
            "Closed %s: reason=%s, ratchets=%d, P&L=%s",
            bracket.product_id,
            reason,
            bracket.ratchet_count,
            bracket.realized_pnl,
        )

    def _persist_journal(self) -> None:
        """Persist completed trades to disk using atomic write."""
        if not self._journal_path:
            return
        data = [t.to_dict() for t in self._completed_trades]
        tmp_path = Path(str(self._journal_path) + ".tmp")
        try:
            self._journal_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, self._journal_path)
        except OSError:
            logger.exception("Failed to persist trade journal to %s", self._journal_path)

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
                bracket.product_id, exit_side, bracket.tp_price, order_id,
            )
            return order_id
        except CoinbaseAPIError as exc:
            logger.error("Failed to place TP for %s: %s", bracket.product_id, exc)
            return None

    async def _place_stop_loss(self, bracket: RatchetBracket) -> str | None:
        """Place a stop-limit GTC stop-loss order (safety net with slippage).

        The primary exit is the soft stop in RatchetManager. This broker-side
        stop only fires if GUARDIAN crashes. Slippage buffer ensures it fills
        even on thin books.
        """
        if bracket.sl_price is None:
            return None
        exit_side = "SELL" if bracket.side == "LONG" else "BUY"
        slippage = bracket.sl_slippage_ticks * bracket.tick_size
        if exit_side == "SELL":
            limit_price = round_to_tick(bracket.sl_price - slippage, bracket.tick_size)
        else:
            limit_price = round_to_tick(bracket.sl_price + slippage, bracket.tick_size)
        try:
            order_id = await self._client.create_stop_limit_order(
                product_id=bracket.product_id,
                side=exit_side,
                size=str(bracket.quantity),
                stop_price=str(bracket.sl_price),
                limit_price=str(limit_price),
            )
            logger.info(
                "Placed SL for %s: %s stop @ %.4f (order %s)",
                bracket.product_id, exit_side, bracket.sl_price, order_id,
            )
            return order_id
        except CoinbaseAPIError as exc:
            logger.error("Failed to place SL for %s: %s", bracket.product_id, exc)
            return None

    async def _recreate_stop_loss(self, bracket: RatchetBracket) -> None:
        """Re-create a missing SL order."""
        new_id = await self._place_stop_loss(bracket)
        if new_id:
            bracket.sl_order_id = new_id
            self._tracker.persist()
        else:
            logger.critical(
                "FAILED to re-create SL for %s -- position remains UNPROTECTED",
                bracket.product_id,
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
