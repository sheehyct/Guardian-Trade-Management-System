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


async def main(dry_run: bool = False):
    """Main Coinbase GUARDIAN lifecycle."""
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
            "  %s: %s (tick=%.4f, TP=%d ticks, SL=%d ticks, "
            "ratchet step=%d, trail=%.0f%%)",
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

        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=config,
            dry_run=dry_run,
            sl_in_flight=ratchet_manager.sl_in_flight,
        )

        # Health check (optional -- uses Tradier HealthCheck if available)
        health = None
        try:
            from guardian.health_check import HealthCheck
            health = HealthCheck(config.health_file)
            logger.info("Health check: %s", config.health_file)
        except (ImportError, OSError):
            logger.debug("Health check disabled (module not available or write failed)")

        event_loop = CoinbaseEventLoop(
            config=config,
            price_feed=price_feed,
            ratchet_manager=ratchet_manager,
            position_detector=detector,
            tracker=tracker,
            health_check=health,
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
    args = parser.parse_args()

    try:
        asyncio.run(main(dry_run=args.dry_run))
    except KeyboardInterrupt:
        logging.info("Coinbase GUARDIAN shutdown by user")
