"""
Price monitor orchestrator.

Bridges price sources (REST/WebSocket) with ExitBracket MFE/MAE tracking.
Manages position lifecycle: subscribe on new fill, unsubscribe on close.
"""

import logging
from datetime import datetime

from guardian.exit_manager import ExitBracket
from guardian.price_source import PriceSource, PriceUpdate

logger = logging.getLogger("guardian.price")


class PriceMonitor:
    """Orchestrates real-time price monitoring for active positions.

    Receives price updates from a PriceSource backend and updates
    MFE/MAE fields on tracked ExitBrackets. Optionally evaluates
    trailing stop conditions via TrailingStopManager.
    """

    def __init__(self, price_source: PriceSource, position_tracker,
                 trailing_stop_manager=None):
        self._source = price_source
        self._tracker = position_tracker
        self._trailing = trailing_stop_manager
        self._brackets: dict[str, ExitBracket] = {}
        self._source.set_callback(self._on_prices)

    def track_position(self, bracket: ExitBracket) -> None:
        """Start tracking a position for price updates.

        Initializes MFE/MAE to entry price and subscribes to price data.
        """
        symbol = bracket.position_symbol
        self._brackets[symbol] = bracket

        # Initialize MFE/MAE at entry price
        if bracket.mfe_price is None:
            bracket.mfe_price = bracket.entry_price
        if bracket.mae_price is None:
            bracket.mae_price = bracket.entry_price
        if bracket.mfe_pct is None:
            bracket.mfe_pct = 0.0
        if bracket.mae_pct is None:
            bracket.mae_pct = 0.0

        self._source.subscribe({symbol})
        logger.info(
            "Tracking price for %s (entry=$%.2f)", symbol, bracket.entry_price
        )

    def untrack_position(self, symbol: str) -> None:
        """Stop tracking a position (position closed)."""
        if symbol in self._brackets:
            del self._brackets[symbol]
            self._source.unsubscribe({symbol})
            logger.info("Stopped tracking price for %s", symbol)

    async def start(self) -> None:
        """Start the price source backend."""
        await self._source.start()
        logger.info("PriceMonitor started")

    async def stop(self) -> None:
        """Stop the price source backend."""
        await self._source.stop()
        logger.info("PriceMonitor stopped")

    def _on_prices(self, updates: dict[str, PriceUpdate]) -> None:
        """Callback from price source: update MFE/MAE on brackets."""
        changed = False
        for symbol, update in updates.items():
            bracket = self._brackets.get(symbol)
            if not bracket:
                continue

            try:
                price = update.price
                entry = bracket.entry_price
                if not entry or entry <= 0:
                    logger.warning(
                        "Skipping MFE/MAE for %s: invalid entry_price=%s",
                        symbol, entry,
                    )
                    continue
                now = update.timestamp

                # Update current price
                bracket.current_price = price
                bracket.last_price_update = now

                # Update MFE (highest price seen)
                if bracket.mfe_price is None or price > bracket.mfe_price:
                    bracket.mfe_price = price
                    bracket.mfe_pct = round((price - entry) / entry, 4)
                    logger.debug(
                        "%s new MFE: $%.2f (+%.1f%%)",
                        symbol, price, bracket.mfe_pct * 100,
                    )

                # Update MAE (lowest price seen)
                if bracket.mae_price is None or price < bracket.mae_price:
                    bracket.mae_price = price
                    bracket.mae_pct = round((price - entry) / entry, 4)
                    logger.debug(
                        "%s new MAE: $%.2f (%.1f%%)",
                        symbol, price, bracket.mae_pct * 100,
                    )

                changed = True
            except Exception:
                logger.exception(
                    "Error updating MFE/MAE for %s (price=%s, entry=%s)",
                    symbol, update.price, bracket.entry_price,
                )

        if changed:
            try:
                self._tracker.persist()
            except Exception:
                logger.exception("Failed to persist MFE/MAE updates to state file")

            # Evaluate trailing stop conditions after MFE/MAE update
            if self._trailing:
                for symbol in updates:
                    bracket = self._brackets.get(symbol)
                    if bracket:
                        try:
                            self._trailing.evaluate(bracket)
                        except Exception:
                            logger.exception(
                                "Trailing stop evaluation failed for %s", symbol
                            )
