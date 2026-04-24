"""
GUARDIAN main entry point.
Start before market open. Runs until market close or manual stop.

Usage:
    uv run python scripts/run_guardian.py --sandbox
    uv run python scripts/run_guardian.py --sandbox --dry-run
    uv run python scripts/run_guardian.py  # Live mode
"""

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from guardian.config import load_config

logger = logging.getLogger("guardian")


async def _heartbeat_loop(health_check, shutdown_event, interval=60):
    """Periodic heartbeat to keep health file fresh for external monitors."""
    while not shutdown_event.is_set():
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            break  # shutdown signaled
        except asyncio.TimeoutError:
            pass
        try:
            health_check.heartbeat()
        except OSError:
            logger.exception("Heartbeat write failed (non-fatal)")


def setup_logging(log_dir: Path, level: str = "INFO"):
    """Configure root logger with console and file handlers."""
    log_dir.mkdir(parents=True, exist_ok=True)

    fmt = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    formatter = logging.Formatter(fmt)

    # Console handler
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)

    # File handler
    file_handler = logging.FileHandler(log_dir / "guardian.log")
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.addHandler(console)
    root.addHandler(file_handler)


async def main(config):
    """Main GUARDIAN event loop."""
    # Lazy imports - these modules may not exist yet during parallel dev
    from guardian.tradier_client import TradierClient
    from guardian.account_monitor import AccountMonitor
    from guardian.trade_logger import TradeLogger

    try:
        from guardian.position_tracker import PositionTracker
    except ImportError:
        PositionTracker = None

    try:
        from guardian.exit_manager import ExitManager
    except ImportError:
        ExitManager = None

    try:
        from guardian.exit_profile_manager import ExitProfileManager
    except ImportError:
        ExitProfileManager = None

    try:
        from guardian.health_check import HealthCheck
    except ImportError:
        HealthCheck = None

    try:
        from guardian.vix_monitor import VixMonitor
    except ImportError:
        VixMonitor = None

    try:
        from guardian.price_monitor import PriceMonitor
        from guardian.rest_price_source import RestPriceSource
        from guardian.ws_price_source import WebSocketPriceSource
    except ImportError:
        PriceMonitor = None

    try:
        from guardian.trailing_stop_manager import TrailingStopManager
    except ImportError:
        TrailingStopManager = None

    try:
        from guardian.atlas_bridge import AtlasBridge
    except ImportError:
        AtlasBridge = None

    async with TradierClient(config.tradier, dry_run=config.dry_run) as client:
        # Initialize components
        tracker = PositionTracker(config.state_file) if PositionTracker else None
        if tracker:
            expired = tracker.remove_expired_positions()
            if expired:
                logger.warning("Removed %d expired positions: %s", len(expired), expired)
        journal = TradeLogger(config.trade_journal_path)
        health = None
        if HealthCheck:
            health_file = config.state_file.parent / "guardian_health.json"
            try:
                health = HealthCheck(health_file)
            except OSError:
                logger.exception(
                    "Failed to initialize health file at %s -- "
                    "health monitoring disabled", health_file,
                )

        # Load per-category exit profiles (V2)
        profile_manager = None
        if ExitProfileManager:
            profile_manager = ExitProfileManager()
            if profile_manager.is_loaded:
                logger.info(
                    "Exit profiles loaded: %d categories", profile_manager.profile_count
                )
            else:
                logger.info("No exit profiles — using flat config percentages")

        # Initialize VIX regime monitor
        vix_monitor = None
        if VixMonitor and config.vix.enabled:
            vix_monitor = VixMonitor(client, config, health_check=health)

        if ExitManager and tracker:
            exit_mgr = ExitManager(config, client, tracker,
                                   profile_manager=profile_manager,
                                   vix_monitor=vix_monitor)
        else:
            exit_mgr = None
            logger.warning("ExitManager or PositionTracker unavailable - fill handling disabled")

        # Initialize TrailingStopManager (Phase 3)
        trailing_manager = None
        if TrailingStopManager and tracker:
            trailing_manager = TrailingStopManager(
                client, tracker, dry_run=config.dry_run,
            )

        # Initialize PriceMonitor for MFE/MAE tracking
        price_monitor = None
        if PriceMonitor and tracker and config.price_monitor.enabled:
            pm_cfg = config.price_monitor
            backend_choice = pm_cfg.backend

            if backend_choice == "websocket" and config.tradier.sandbox:
                logger.warning(
                    "WebSocket price source unavailable on sandbox — "
                    "falling back to REST polling"
                )
                backend_choice = "rest"

            if backend_choice == "websocket":
                price_source = WebSocketPriceSource(
                    client, ws_url=config.tradier.effective_ws_url
                )
            else:
                price_source = RestPriceSource(
                    client, poll_interval=pm_cfg.poll_interval_seconds
                )

            price_monitor = PriceMonitor(
                price_source, tracker,
                trailing_stop_manager=trailing_manager,
            )

            # Re-track any active positions from state file
            for bracket in tracker.get_active_positions():
                price_monitor.track_position(bracket)

            logger.info(
                "PriceMonitor initialized: backend=%s, interval=%.1fs",
                backend_choice, pm_cfg.poll_interval_seconds,
            )

        # Ensure VIX regime is known before recovering positions so that
        # recovered brackets get the correct regime-adjusted exits.
        if vix_monitor:
            await vix_monitor.poll_once()

        # Recover unmanaged positions at startup -- attach exit brackets
        # to any broker positions that lack them (e.g. fills during downtime).
        # Brackets are collected here; order IDs are registered with the
        # monitor after it is created (below).
        recovered_brackets = []
        if tracker and exit_mgr:
            broker_positions = await client.get_positions()
            unmanaged = tracker.get_unmanaged_positions(broker_positions)
            for pos in unmanaged:
                symbol = pos.get("symbol")
                cost_basis = pos.get("cost_basis", 0)
                quantity = pos.get("quantity", 0)
                if not symbol or not quantity:
                    continue

                # Derive entry price: options cost_basis includes 100x multiplier
                from guardian.trade_classifier import parse_occ_symbol
                is_option = parse_occ_symbol(symbol) is not None
                if is_option:
                    entry_price = cost_basis / (quantity * 100)
                else:
                    entry_price = cost_basis / quantity

                logger.info(
                    "Recovering unmanaged position: %s qty=%s entry=$%.2f",
                    symbol, quantity, entry_price,
                )
                synthetic_event = {
                    "option_symbol": symbol if is_option else None,
                    "symbol": symbol,
                    "avg_fill_price": entry_price,
                    "exec_quantity": quantity,
                    "status": "filled",
                    "side": "buy_to_open",
                }
                try:
                    bracket = await exit_mgr.handle_new_fill(synthetic_event)
                    recovered_brackets.append(bracket)
                    if price_monitor:
                        price_monitor.track_position(bracket)
                    logger.info(
                        "Recovered %s: Target=$%.2f, Stop=$%.2f",
                        symbol, bracket.profit_target_price,
                        bracket.stop_loss_price,
                    )
                except Exception:
                    logger.exception(
                        "Failed to recover position %s -- "
                        "position has NO exit orders", symbol,
                    )

        # Wire up the callback chain
        monitor = None

        async def on_fill(event):
            if exit_mgr and monitor:
                bracket = await exit_mgr.handle_new_fill(event)
                # Register order IDs -- isolate so a failure here does not
                # prevent price tracking from starting.
                try:
                    for oid in (bracket.oco_order_id, bracket.profit_order_id,
                                bracket.stop_order_id):
                        if oid is not None:
                            monitor.register_managed_order(oid)
                except Exception:
                    logger.exception(
                        "Failed to register managed orders for %s -- "
                        "exit fills may not be detected",
                        bracket.position_symbol,
                    )
                try:
                    if price_monitor:
                        price_monitor.track_position(bracket)
                except Exception:
                    logger.exception(
                        "Failed to start price tracking for %s",
                        bracket.position_symbol,
                    )
            else:
                logger.info("Fill detected but no exit manager - logging only: %s", event)

        async def on_managed_fill(event):
            """Handle exit order fill: journal trade, untrack, clean up."""
            symbol = event.get("option_symbol") or event.get("symbol")
            if not symbol:
                logger.error(
                    "on_managed_fill received event with no symbol -- "
                    "cannot journal or clean up: %s", event,
                )
                return
            bracket = tracker.get_position(symbol) if tracker else None
            if bracket:
                try:
                    from guardian.trade_logger import build_completed_trade
                    trade = build_completed_trade(bracket, event)
                    journal.record_trade(trade)
                except Exception:
                    logger.exception(
                        "Failed to record completed trade for %s -- "
                        "trade data may be lost", symbol,
                    )
            else:
                logger.warning(
                    "Exit fill for %s but no bracket in tracker -- "
                    "trade will NOT be journaled (order_id=%s)",
                    symbol, event.get("id"),
                )
            if price_monitor:
                price_monitor.untrack_position(symbol)
            if tracker:
                tracker.remove_position(symbol)

        monitor = AccountMonitor(
            config, client, on_fill_callback=on_fill, exit_manager=exit_mgr,
            health_check=health, on_managed_fill=on_managed_fill,
        )

        # Wire TrailingStopManager to AccountMonitor
        if trailing_manager:
            trailing_manager.set_monitor(monitor)

        # Register managed order IDs for recovered positions
        for bracket in recovered_brackets:
            if bracket.oco_order_id:
                monitor.register_managed_order(bracket.oco_order_id)
            if bracket.profit_order_id:
                monitor.register_managed_order(bracket.profit_order_id)
            if bracket.stop_order_id:
                monitor.register_managed_order(bracket.stop_order_id)

        # Also register order IDs for positions loaded from state file
        for bracket in tracker.get_active_positions():
            if bracket.oco_order_id:
                monitor.register_managed_order(bracket.oco_order_id)
            if bracket.profit_order_id:
                monitor.register_managed_order(bracket.profit_order_id)
            if bracket.stop_order_id:
                monitor.register_managed_order(bracket.stop_order_id)
            if bracket.trailing_stop_order_id:
                monitor.register_managed_order(bracket.trailing_stop_order_id)

        # -------------------------------------------------------
        # Trailing stop recovery: detect brackets that entered
        # trailing state but have no stop order (placement failed
        # during activation or ratchet).
        # -------------------------------------------------------
        for bracket in tracker.get_active_positions():
            if not (bracket.trailing_stop_active and bracket.trailing_stop_order_id is None):
                continue  # healthy or not trailing
            symbol = bracket.position_symbol
            # Determine recovery stop price
            if bracket.trailing_stop_price and bracket.trailing_stop_price > 0:
                recovery_price = bracket.trailing_stop_price
            elif bracket.mfe_price and bracket.trailing_distance_pct:
                recovery_price = round(
                    bracket.mfe_price * (1 - bracket.trailing_distance_pct), 2
                )
            else:
                recovery_price = bracket.stop_loss_price
            # Floor at original stop loss
            recovery_price = max(recovery_price, bracket.stop_loss_price)

            logger.warning(
                "TRAILING STOP RECOVERY: %s has trailing_stop_active=True "
                "but no order ID -- placing stop at $%.2f",
                symbol, recovery_price,
            )
            if config.dry_run:
                logger.info(
                    "DRY-RUN: would place trailing stop for %s at $%.2f",
                    symbol, recovery_price,
                )
                bracket.trailing_stop_price = recovery_price
                bracket.trailing_stop_order_id = 0
                tracker.persist()
                continue
            try:
                resp = await client.place_stop_order(
                    option_symbol=symbol,
                    quantity=bracket.entry_quantity,
                    stop_price=recovery_price,
                )
                order_id = resp.get("order", {}).get("id")
                bracket.trailing_stop_price = recovery_price
                bracket.trailing_stop_order_id = order_id
                if order_id:
                    monitor.register_managed_order(order_id)
                tracker.persist()
                logger.info(
                    "TRAILING STOP RECOVERED for %s: stop=$%.2f, order=#%s",
                    symbol, recovery_price, order_id,
                )
            except Exception:
                logger.critical(
                    "TRAILING STOP RECOVERY FAILED for %s -- "
                    "position remains UNPROTECTED at startup",
                    symbol, exc_info=True,
                )

        # Initialize ATLAS Signal Bridge (optional, config-gated)
        atlas_bridge = None
        if AtlasBridge and config.atlas_bridge.enabled:
            ab_cfg = config.atlas_bridge
            if not ab_cfg.executions_path:
                logger.warning(
                    "ATLAS bridge enabled but no executions_path configured -- "
                    "bridge will not start"
                )
            else:
                atlas_bridge = AtlasBridge(
                    executions_path=Path(ab_cfg.executions_path),
                    poll_interval=ab_cfg.poll_interval_seconds,
                    dry_run=config.dry_run,
                    mirrored_signals_path=ab_cfg.mirrored_signals_path,
                )

                async def on_atlas_mirror(entry):
                    """Mirror an ATLAS entry to Tradier via buy_to_open."""
                    osi_symbol = entry.get("osi_symbol")
                    contracts = entry.get("contracts", 1)
                    premium = entry.get("premium", 0)
                    signal_key = entry.get("signal_key", "unknown")

                    # Place buy_to_open limit order at ATLAS premium
                    resp = await client.place_option_order(
                        option_symbol=osi_symbol,
                        side="buy_to_open",
                        quantity=contracts,
                        order_type="limit",
                        price=premium,
                        duration="day",
                    )
                    order_id = resp.get("order", {}).get("id")
                    logger.info(
                        "ATLAS MIRROR ORDER: %s -> %s (%d @ $%.2f) order=#%s",
                        signal_key, osi_symbol, contracts, premium, order_id,
                    )

                atlas_bridge.set_mirror_callback(on_atlas_mirror)

        # Graceful shutdown
        shutdown_event = asyncio.Event()

        def _signal_handler():
            logger.info("Shutdown signal received")
            shutdown_event.set()
            asyncio.ensure_future(monitor.stop())

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _signal_handler)
            except NotImplementedError:
                # Windows does not support add_signal_handler
                pass

        # Print startup banner
        logger.info("=" * 60)
        logger.info("GUARDIAN EXIT MANAGEMENT SYSTEM - ACTIVE")
        logger.info(
            "Mode: %s%s",
            "SANDBOX" if config.tradier.sandbox else "LIVE",
            " (DRY-RUN)" if config.dry_run else "",
        )
        if profile_manager and profile_manager.is_loaded:
            logger.info(
                "Exit profiles: %d categories (per-asset brackets)",
                profile_manager.profile_count,
            )
        else:
            logger.info("Profit target: %.0f%%", config.exit_rules.profit_target_pct * 100)
            logger.info("Stop loss: %.0f%%", config.exit_rules.stop_loss_pct * 100)
        logger.info(
            "EOD flatten: %s @ %s",
            config.exit_rules.eod_flatten,
            config.exit_rules.eod_flatten_time,
        )
        if vix_monitor:
            vix_level = vix_monitor.current_vix
            vix_regime = vix_monitor.current_regime.value
            if vix_level is not None:
                logger.info("VIX: %.2f (%s regime)", vix_level, vix_regime)
            else:
                logger.info("VIX: awaiting first poll (%s regime)", vix_regime)
        else:
            logger.info("VIX monitoring: disabled")
        if price_monitor:
            logger.info("Price monitor: %s (%.0fs interval)",
                         backend_choice, config.price_monitor.poll_interval_seconds)
        else:
            logger.info("Price monitor: disabled")
        if trailing_manager:
            logger.info("Trailing stops: enabled")
        else:
            logger.info("Trailing stops: disabled")
        if atlas_bridge:
            logger.info(
                "ATLAS bridge: watching %s (%.0fs interval)",
                config.atlas_bridge.executions_path,
                config.atlas_bridge.poll_interval_seconds,
            )
        else:
            logger.info("ATLAS bridge: disabled")
        logger.info("=" * 60)
        logger.info("Listening for trades... Enter positions via TradingView/Tradier.")

        if health:
            try:
                health.update(status="running", active_positions=len(
                    tracker.get_active_positions() if tracker else []
                ))
            except OSError:
                logger.exception("Health file startup update failed -- continuing")

        # Start periodic heartbeat so external monitors can detect liveness
        heartbeat_task = None
        if health:
            heartbeat_task = asyncio.create_task(
                _heartbeat_loop(health, shutdown_event), name="heartbeat"
            )

        # Start VIX monitor, PriceMonitor, and ATLAS bridge before main loop
        if vix_monitor:
            await vix_monitor.start()
        if price_monitor:
            await price_monitor.start()
        if atlas_bridge:
            await atlas_bridge.start()

        try:
            await monitor.start()
        finally:
            # Ensure clean WebSocket shutdown (idempotent with signal handler)
            try:
                await monitor.stop()
            except Exception:
                logger.exception("Monitor stop failed during cleanup")
            if atlas_bridge:
                await atlas_bridge.stop()
            if heartbeat_task and not heartbeat_task.done():
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
            if price_monitor:
                await price_monitor.stop()
            if vix_monitor:
                await vix_monitor.stop()
            if health:
                try:
                    health.update(status="stopped", websocket_connected=False)
                except OSError:
                    logger.exception("Health file shutdown update failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="GUARDIAN Exit Management System")
    parser.add_argument("--sandbox", action="store_true", help="Use paper trading sandbox")
    parser.add_argument("--dry-run", action="store_true", help="Log only, no real orders")
    args = parser.parse_args()

    config = load_config(
        sandbox=args.sandbox if args.sandbox else None,
        dry_run=args.dry_run,
    )
    setup_logging(config.log_dir)

    if not config.dry_run and not config.tradier.is_configured:
        logging.critical(
            "Tradier credentials not configured. "
            "Set TRADIER_API_TOKEN and TRADIER_ACCOUNT_ID environment variables."
        )
        sys.exit(1)

    if not config.tradier.sandbox and not config.dry_run:
        logging.warning("=" * 60)
        logging.warning("LIVE TRADING MODE -- REAL MONEY AT RISK")
        logging.warning("Account: %s", config.tradier.account_id)
        logging.warning("Set TRADIER_SANDBOX=true for paper trading")
        logging.warning("=" * 60)

    try:
        asyncio.run(main(config))
    except KeyboardInterrupt:
        logging.info("GUARDIAN shutdown by user")
