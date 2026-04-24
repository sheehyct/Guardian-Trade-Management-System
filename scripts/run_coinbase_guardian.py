"""
Coinbase GUARDIAN entry point.
Monitors FCM futures positions and manages ratchet exit orders.

Usage:
    uv run python scripts/run_coinbase_guardian.py --dry-run
    uv run python scripts/run_coinbase_guardian.py
"""

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

logger = logging.getLogger("guardian.coinbase")


def setup_logging(log_dir: Path, level: str = "INFO"):
    """Configure root logger with console and file handlers."""
    log_dir.mkdir(parents=True, exist_ok=True)

    fmt = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    formatter = logging.Formatter(fmt)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)

    file_handler = logging.FileHandler(log_dir / "coinbase_guardian.log")
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.addHandler(console)
    root.addHandler(file_handler)


async def main(
    dry_run: bool = False,
    no_tick_log: bool = False,
    only: str | None = None,
    skip: str | None = None,
    disable_ladder: str | None = None,
):
    """Main Coinbase GUARDIAN lifecycle."""
    from guardian.coinbase.cli_overrides import CliOverrideError, apply_cli_overrides
    from guardian.coinbase.client import CoinbaseClient
    from guardian.coinbase.config import load_coinbase_config
    from guardian.coinbase.event_loop import CoinbaseEventLoop
    from guardian.coinbase.position_detector import PositionDetector
    from guardian.coinbase.position_tracker import CoinbasePositionTracker
    from guardian.coinbase.price_feed import CoinbasePriceFeed
    from guardian.coinbase.ratchet_manager import RatchetManager

    # Load config
    config = load_coinbase_config(dry_run=dry_run)
    setup_logging(config.log_dir)

    # S1b (GUARDIAN-34): apply CLI overrides on top of YAML-loaded config.
    # --only / --skip narrow the instruments dict; --disable-ladder unsets
    # tp_ladder on all or targeted instruments so the existing ladder-None
    # fallback in _adopt_position places a single static TP instead.
    try:
        apply_cli_overrides(config, only=only, skip=skip, disable_ladder=disable_ladder)
    except CliOverrideError as exc:
        logger.critical("Invalid CLI override: %s", exc)
        sys.exit(1)

    # Credential check (skip for dry-run)
    if not dry_run and not config.api.is_configured:
        logger.critical(
            "Coinbase API credentials not configured. "
            "Set COINBASE_API_KEY_NAME and COINBASE_API_KEY_SECRET "
            "environment variables."
        )
        sys.exit(1)

    # Startup banner
    logger.info("=" * 60)
    logger.info("COINBASE GUARDIAN - FCM FUTURES RATCHET EXIT MANAGER")
    logger.info(
        "Mode: %s",
        "DRY-RUN (no real orders)" if dry_run else "LIVE",
    )
    logger.info("Instruments: %d configured", len(config.instruments))
    for key, inst in config.instruments.items():
        logger.info(
            "  %s: %s (tick=%.4f, TP=%d ticks, SL=%d ticks, ratchet step=%d, trail=%.0f%%)",
            key,
            inst.display_name,
            inst.tick_size,
            inst.default_tp_ticks,
            inst.default_sl_ticks,
            inst.ratchet.ratchet_step,
            inst.ratchet.sl_trail_ratio * 100,
        )
    logger.info(
        "Intervals: price=%.1fs, positions=%.0fs, health=%.0fs",
        config.price_poll_interval,
        config.position_poll_interval,
        config.order_check_interval,
    )
    logger.info("State file: %s", config.state_file)
    logger.info("=" * 60)

    # Initialize components
    async with CoinbaseClient(config.api, dry_run=dry_run) as client:
        tracker = CoinbasePositionTracker(config.state_file)

        price_feed = CoinbasePriceFeed(
            client=client,
            poll_interval=config.price_poll_interval,
        )

        ratchet_manager = RatchetManager(
            client=client,
            tracker=tracker,
            dry_run=dry_run,
        )

        # S3 (GUARDIAN-35): default on_position_diverged hook logs CRITICAL
        # only. Phase 8a Telegram will replace this with a remote alert
        # path so the operator can intervene without desktop access.
        def _on_position_diverged(bracket, reason: str) -> None:
            logger.critical(
                "on_position_diverged: %s (side=%s, qty=%s, managed_qty=%s) "
                "reason=%s -- management halted until restart",
                bracket.product_id,
                bracket.side,
                bracket.quantity,
                bracket.managed_quantity,
                reason,
            )

        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=config,
            dry_run=dry_run,
            sl_in_flight=ratchet_manager.sl_in_flight,
            on_position_closed=ratchet_manager.on_position_closed,
            on_position_diverged=_on_position_diverged,
        )

        # Health check (optional -- uses Tradier HealthCheck if available)
        health = None
        try:
            from guardian.health_check import HealthCheck

            health = HealthCheck(config.health_file)
            logger.info("Health check: %s", config.health_file)
        except (ImportError, OSError):
            logger.debug("Health check disabled (module not available or write failed)")

        # Phase 1 read-only tick logger (feature-flagged).
        from guardian.coinbase.tick_logger import TickLogger

        # Phase 1.6: per-instrument regime threshold override. Resolves a
        # product_id (e.g. "GOL-27MAY26-CDE") to the instrument key (e.g.
        # "GOL") via the same prefix logic used by PositionDetector, then
        # pulls atr_pct_thresholds off the instrument's regime block if set.
        def _regime_threshold_lookup(product_id: str) -> tuple[float, float] | None:
            inst = config.instruments.get(product_id)
            if inst is None:
                prefix = product_id.split("-")[0]
                inst = config.instruments.get(prefix)
            if inst is None and "-" in product_id:
                parts = product_id.split("-")
                if len(parts) >= 2:
                    inst = config.instruments.get(f"{parts[0]}-{parts[1]}")
            if inst is None or inst.regime is None:
                return None
            return inst.regime.atr_pct_thresholds

        tick_logger = await TickLogger.start_if_enabled(
            config.tick_logger,
            config.api,
            client,
            dry_run=dry_run,
            disabled_by_flag=no_tick_log,
            threshold_lookup=_regime_threshold_lookup,
        )

        # Dynamic subscription: extend the tick logger's WS subscription when
        # new positions are adopted mid-session, so we capture ticks for any
        # managed product that opened after startup.
        async def _on_new_product(product_id: str) -> None:
            if tick_logger is not None:
                await tick_logger.subscribe_additional([product_id])

        # S1a (GUARDIAN-33): reconcile tracker state against broker reality
        # before the event loop starts. Interactive menu on a TTY; HALT on
        # divergence in non-interactive mode. This is the safety gate that
        # would have caught the 04-22 SLR state/broker divergence.
        from guardian.coinbase.startup_flow import reconcile_and_apply
        from guardian.coinbase.startup_menu import MenuAborted

        try:
            skip_set = await reconcile_and_apply(
                tracker,
                client,
                is_interactive=sys.stdin.isatty(),
                config=config,
            )
        except MenuAborted as exc:
            logger.critical("Startup reconciliation aborted: %s", exc)
            if tick_logger is not None:
                await tick_logger.stop()
            sys.exit(1)

        event_loop = CoinbaseEventLoop(
            config=config,
            price_feed=price_feed,
            ratchet_manager=ratchet_manager,
            position_detector=detector,
            tracker=tracker,
            health_check=health,
            on_new_product=_on_new_product if tick_logger is not None else None,
            skip_set=skip_set,
        )

        # Graceful shutdown on signals
        loop = asyncio.get_running_loop()

        def _signal_handler():
            logger.info("Shutdown signal received")
            event_loop.request_shutdown()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _signal_handler)
            except NotImplementedError:
                # Windows does not support add_signal_handler
                pass

        logger.info("Starting event loop... Monitoring futures positions.")

        try:
            await event_loop.run_until_shutdown()
        except KeyboardInterrupt:
            logger.info("Shutdown by user (KeyboardInterrupt)")
            await event_loop.stop()
        finally:
            if tick_logger is not None:
                await tick_logger.stop()

    logger.info("Coinbase GUARDIAN stopped cleanly")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Coinbase GUARDIAN - FCM Futures Ratchet Exit Manager"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log only, no real orders placed",
    )
    parser.add_argument(
        "--no-tick-log",
        action="store_true",
        help="Disable the Phase 1 tick logger for this run (overrides config)",
    )
    parser.add_argument(
        "--only",
        default=None,
        metavar="KEYS",
        help=(
            "Manage only the listed instrument keys this session "
            "(comma-separated, e.g. --only GOL,SLR). Mutually exclusive "
            "with --skip."
        ),
    )
    parser.add_argument(
        "--skip",
        default=None,
        metavar="KEYS",
        help=("Skip the listed instrument keys this session (comma-separated, e.g. --skip BIP)."),
    )
    parser.add_argument(
        "--disable-ladder",
        nargs="?",
        const="",
        default=None,
        metavar="KEYS",
        help=(
            "Disable the TP ladder for this session. Pass the flag alone "
            "to disable across all instruments, or with a comma-separated "
            "list to target specific ones (e.g. --disable-ladder GOL,SLR)."
        ),
    )
    args = parser.parse_args()

    try:
        asyncio.run(
            main(
                dry_run=args.dry_run,
                no_tick_log=args.no_tick_log,
                only=args.only,
                skip=args.skip,
                disable_ladder=args.disable_ladder,
            )
        )
    except KeyboardInterrupt:
        logging.info("Coinbase GUARDIAN shutdown by user")
