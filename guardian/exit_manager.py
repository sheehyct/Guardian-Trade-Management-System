"""
Exit rule engine. Receives fill notifications, calculates exit prices,
and submits OCO bracket exit orders to Tradier.

Key responsibilities:
- Calculate profit target and stop loss prices from fill data
- Submit OCO bracket exit orders via Tradier REST API
- Track submitted exit orders and their status
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from guardian.config import GuardianConfig
from guardian.trade_classifier import classify_trade
from guardian.tradier_client import TradierAPIError

logger = logging.getLogger("guardian.exits")


@dataclass
class ExitBracket:
    """Represents a pair of exit orders for a position."""

    position_symbol: str
    entry_price: float
    entry_quantity: int
    profit_target_price: float
    stop_loss_price: float
    profit_order_id: int | None = None
    stop_order_id: int | None = None
    oco_order_id: int | None = None  # Parent OCO order ID
    profile_key: str | None = None
    vix_regime: str | None = None
    vix_at_entry: float | None = None
    status: str = "pending"  # pending, active, trailing, completed
    created_at: datetime = field(default_factory=datetime.now)

    # Price monitoring fields (populated by PriceMonitor)
    mfe_price: float | None = None       # Maximum Favorable Excursion price
    mae_price: float | None = None       # Maximum Adverse Excursion price
    mfe_pct: float | None = None         # MFE as percentage of entry
    mae_pct: float | None = None         # MAE as percentage of entry
    current_price: float | None = None   # Last observed price
    last_price_update: datetime | None = None  # Timestamp of last price update

    # Trailing stop fields (Phase 3)
    trailing_stop_active: bool = False
    trailing_stop_price: float | None = None
    trailing_activation_pct: float | None = None   # From profile at entry
    trailing_distance_pct: float | None = None     # From profile at entry
    trailing_activated_at: datetime | None = None
    trailing_stop_order_id: int | None = None


class ExitManager:
    """Calculates and submits exit orders."""

    def __init__(self, config: GuardianConfig, tradier_client, position_tracker,
                 profile_manager=None, vix_monitor=None):
        self.config = config
        self.client = tradier_client
        self.tracker = position_tracker
        self.profile_manager = profile_manager
        self.vix_monitor = vix_monitor

    def _resolve_exit_params(
        self, symbol: str, entry_price: float
    ) -> tuple[float, float, str | None, str | None, float | None,
               bool, float | None, float | None]:
        """Resolve profit/stop percentages and trailing stop params for a symbol.

        Uses profile_manager if available, otherwise falls back to config.exit_rules.
        When a vix_monitor is present, the current VIX regime is passed to the
        profile manager to select regime-specific overrides.

        Returns (profit_target_pct, stop_loss_pct, profile_key, vix_regime,
                 vix_at_entry, trailing_enabled, trailing_activation_pct,
                 trailing_distance_pct).
        """
        vix_regime = None
        vix_at_entry = None
        if self.vix_monitor is not None:
            vix_regime = self.vix_monitor.current_regime.value
            vix_at_entry = self.vix_monitor.current_vix

        if self.profile_manager is not None:
            try:
                category = classify_trade(symbol, entry_price)
                profile = self.profile_manager.get_profile(
                    category, regime=vix_regime
                )
                if profile is not None:
                    return (
                        profile["profit_target_pct"],
                        profile["stop_loss_pct"],
                        category.key,
                        vix_regime,
                        vix_at_entry,
                        bool(profile.get("trailing_stop_enabled", False)),
                        profile.get("trailing_stop_activation_pct"),
                        profile.get("trailing_stop_distance_pct"),
                    )
            except Exception:
                rules = self.config.exit_rules
                logger.error(
                    "Profile lookup failed for %s — falling back to config defaults "
                    "(target=%.0f%%, stop=%.0f%%)",
                    symbol,
                    rules.profit_target_pct * 100,
                    rules.stop_loss_pct * 100,
                    exc_info=True,
                )

        rules = self.config.exit_rules
        return (rules.profit_target_pct, rules.stop_loss_pct, None, vix_regime,
                vix_at_entry, False, None, None)

    def calculate_exits(self, fill_event: dict) -> ExitBracket:
        """Calculate exit prices from a fill event."""
        entry_price = float(fill_event["avg_fill_price"])
        quantity = int(fill_event["exec_quantity"])
        symbol = fill_event.get("option_symbol") or fill_event.get("symbol")

        (profit_pct, stop_pct, profile_key, vix_regime, vix_at_entry,
         trailing_enabled, trailing_activation_pct, trailing_distance_pct) = (
            self._resolve_exit_params(symbol, entry_price)
        )

        profit_target = round(entry_price * (1 + profit_pct), 2)
        stop_loss = round(entry_price * (1 - stop_pct), 2)

        bracket = ExitBracket(
            position_symbol=symbol,
            entry_price=entry_price,
            entry_quantity=quantity,
            profit_target_price=profit_target,
            stop_loss_price=stop_loss,
            profile_key=profile_key,
            vix_regime=vix_regime,
            vix_at_entry=vix_at_entry,
            trailing_activation_pct=trailing_activation_pct if trailing_enabled else None,
            trailing_distance_pct=trailing_distance_pct if trailing_enabled else None,
        )

        profile_tag = f" [{profile_key}]" if profile_key else ""
        regime_tag = f" VIX={vix_at_entry:.1f}/{vix_regime}" if vix_regime and vix_at_entry is not None else ""
        trailing_tag = " +trail" if trailing_enabled else ""
        logger.info(
            "Exit bracket calculated for %s%s%s%s: Entry=$%.2f, "
            "Target=$%.2f (+%.0f%%), Stop=$%.2f (-%.0f%%)",
            symbol,
            profile_tag,
            regime_tag,
            trailing_tag,
            entry_price,
            profit_target,
            profit_pct * 100,
            stop_loss,
            stop_pct * 100,
        )

        return bracket

    async def submit_bracket(self, bracket: ExitBracket) -> ExitBracket:
        """Submit OCO bracket exit orders to Tradier.

        The POST response only contains the parent order ID and status.
        A follow-up GET is required to retrieve the individual leg order IDs.
        In dry-run mode, synthetic IDs are assigned without network calls.
        """
        response = await self.client.place_oco_order(
            option_symbol=bracket.position_symbol,
            quantity=bracket.entry_quantity,
            profit_limit_price=bracket.profit_target_price,
            stop_price=bracket.stop_loss_price,
        )

        parent_order_id = response.get("order", {}).get("id")

        if self.config.dry_run:
            bracket.oco_order_id = parent_order_id or 0
            bracket.profit_order_id = 0
            bracket.stop_order_id = 0
            bracket.status = "active"
            logger.info(
                "DRY-RUN EXIT BRACKET for %s: Target=$%.2f, Stop=$%.2f",
                bracket.position_symbol,
                bracket.profit_target_price,
                bracket.stop_loss_price,
            )
            return bracket

        # Real mode: fetch leg IDs via GET
        order_detail = await self.client.get_order(parent_order_id)
        bracket.oco_order_id = parent_order_id

        # Normalize single-item response (Tradier returns dict for 1 leg,
        # list for multiple -- see CLAUDE.md S3)
        legs = order_detail.get("leg", [])
        if isinstance(legs, dict):
            legs = [legs]

        # Identify legs by order type rather than position
        for leg in legs:
            leg_type = leg.get("type", "").lower()
            leg_id = leg.get("id")
            if leg_type == "limit":
                bracket.profit_order_id = leg_id
            elif leg_type == "stop":
                bracket.stop_order_id = leg_id

        if not bracket.profit_order_id or not bracket.stop_order_id:
            logger.error(
                "OCO leg identification failed for %s: expected limit+stop "
                "legs but got %s -- bracket may be incomplete",
                bracket.position_symbol,
                [leg.get("type") for leg in legs],
            )

        bracket.status = "active"

        logger.info(
            "EXIT ORDERS LIVE for %s: Profit target #%s @ $%.2f, "
            "Stop loss #%s @ $%.2f",
            bracket.position_symbol,
            bracket.profit_order_id,
            bracket.profit_target_price,
            bracket.stop_order_id,
            bracket.stop_loss_price,
        )

        return bracket

    async def flatten_all(self) -> list[str]:
        """Cancel all active OCO brackets and submit market sell orders.

        Used by the EOD flatten scheduler. Each position is handled
        independently so a failure on one does not block the others.
        Cancel and sell are separate phases so the log makes the
        intermediate state clear on failure.

        Returns a list of symbols that were successfully flattened.
        """
        active = self.tracker.get_active_positions()
        if not active:
            logger.info("EOD flatten: no active positions to close")
            return []

        logger.info(
            "EOD flatten: closing %d active position(s): %s",
            len(active),
            [b.position_symbol for b in active],
        )

        flattened: list[str] = []
        for bracket in active:
            symbol = bracket.position_symbol

            # Phase 1: cancel all exit order legs (OCO + trailing stop)
            for order_id in (bracket.profit_order_id, bracket.stop_order_id,
                             bracket.trailing_stop_order_id):
                if order_id is None:
                    continue
                try:
                    await self.client.cancel_order(order_id)
                except TradierAPIError as exc:
                    if exc.status_code == 400:
                        pass  # already filled/cancelled
                    else:
                        logger.error(
                            "EOD flatten: cancel order #%s for %s failed (%s) "
                            "-- attempting market sell anyway",
                            order_id, symbol, exc,
                        )
                except Exception as exc:
                    logger.error(
                        "EOD flatten: cancel order #%s for %s failed (%r) "
                        "-- attempting market sell anyway",
                        order_id, symbol, exc,
                    )

            # Phase 2: submit market sell (always attempt, even if cancel failed)
            try:
                response = await self.client.place_market_order(
                    option_symbol=symbol,
                    quantity=bracket.entry_quantity,
                    side="sell_to_close",
                )
                order_id = response.get("order", {}).get("id")
                logger.info(
                    "EOD flatten: market sell #%s submitted for %s x%d",
                    order_id, symbol, bracket.entry_quantity,
                )
                bracket.status = "flattened"
                self.tracker.remove_position(symbol)
                flattened.append(symbol)

            except Exception:
                logger.exception(
                    "EOD flatten: MARKET SELL FAILED for %s x%d -- "
                    "POSITION IS OPEN WITH NO EXIT ORDERS",
                    symbol, bracket.entry_quantity,
                )

        failed_count = len(active) - len(flattened)
        if failed_count > 0:
            logger.error(
                "EOD flatten INCOMPLETE: %d/%d positions failed to close",
                failed_count, len(active),
            )
        else:
            logger.info(
                "EOD flatten complete: %d/%d positions closed",
                len(flattened), len(active),
            )
        return flattened

    async def handle_new_fill(self, fill_event: dict) -> ExitBracket:
        """Main handler: calculate exits, submit bracket, track position."""
        bracket = self.calculate_exits(fill_event)
        bracket = await self.submit_bracket(bracket)
        self.tracker.add_position(bracket)
        return bracket
