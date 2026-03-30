"""
Smoke test for Coinbase Advanced Trade API connectivity.

Read-only calls only -- no orders placed, no positions modified.
Verifies: credential loading, SDK init, futures balance, positions, product info.
"""

import asyncio
import logging
import sys
from pathlib import Path

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

from guardian.coinbase.config import CoinbaseApiConfig
from guardian.coinbase.client import CoinbaseClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("smoke_test_coinbase")


async def main() -> int:
    load_dotenv(Path(__file__).parent.parent / ".env")

    # Step 1: Load credentials
    config = CoinbaseApiConfig()
    logger.info("Credentials loaded: is_configured=%s", config.is_configured)
    if not config.is_configured:
        logger.error(
            "COINBASE_API_KEY_NAME and COINBASE_API_KEY_SECRET must be set in .env"
        )
        return 1

    # Mask the key for display (show org prefix + last 8 chars)
    key_display = config.api_key_name
    if len(key_display) > 20:
        key_display = key_display[:16] + "..." + key_display[-8:]
    logger.info("API key: %s", key_display)

    # Step 2: Initialize SDK client
    async with CoinbaseClient(config, dry_run=False) as client:
        logger.info("SDK client initialized successfully")

        # Step 3: Futures balance summary (read-only)
        logger.info("--- Futures Balance Summary ---")
        try:
            balance = await client.get_balance_summary()
            if balance:
                for key, value in balance.items():
                    logger.info("  %s: %s", key, value)
            else:
                logger.warning("  Balance summary returned empty (may need futures account)")
        except Exception as e:
            logger.error("  Balance summary failed: %s", e)

        # Step 4: List open positions (read-only)
        logger.info("--- Open Futures Positions ---")
        try:
            positions = await client.list_positions()
            if positions:
                for pos in positions:
                    logger.info("  %s", pos)
            else:
                logger.info("  No open positions (expected for fresh account)")
        except Exception as e:
            logger.error("  List positions failed: %s", e)

        # Step 5: Get product info for a known FCM contract (read-only)
        logger.info("--- Product Info (CL futures) ---")
        try:
            product = await client.get_product("CL-CL-28APR25-CLK5")
            if product:
                for key, value in product.items():
                    logger.info("  %s: %s", key, value)
            else:
                logger.warning("  Product lookup returned None")
        except Exception as e:
            logger.warning("  Product lookup failed (expected if contract expired): %s", e)

        # Step 6: List open orders (read-only)
        logger.info("--- Open Orders ---")
        try:
            orders = await client.list_open_orders()
            logger.info("  %d open orders", len(orders))
            for order in orders[:5]:
                logger.info("  %s", order)
        except Exception as e:
            logger.error("  List orders failed: %s", e)

    logger.info("--- Smoke test complete ---")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
