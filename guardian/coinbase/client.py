"""
Async wrapper around the Coinbase Advanced Trade Python SDK.

All SDK calls are synchronous (requests-based), so we wrap them in
asyncio.to_thread() to avoid blocking the event loop.
"""

import asyncio
import logging
from uuid import uuid4

from guardian.coinbase.config import CoinbaseApiConfig

logger = logging.getLogger("guardian.coinbase.client")

# Retry configuration
MAX_RETRIES = 3
RETRY_BACKOFF = [1.0, 2.0, 4.0]
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class CoinbaseAPIError(Exception):
    """Raised when a Coinbase API call fails."""

    def __init__(self, status_code: int | None, message: str):
        self.status_code = status_code
        super().__init__(f"Coinbase API error ({status_code}): {message}")


class CoinbaseClient:
    """Async client for Coinbase Advanced Trade API (FCM futures).

    Wraps the coinbase-advanced-py SDK. All mutating operations respect
    the dry_run flag.
    """

    def __init__(self, config: CoinbaseApiConfig, dry_run: bool = False):
        self._config = config
        self._dry_run = dry_run
        self._sdk_client = None

    async def __aenter__(self):
        await self._init_sdk()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self._sdk_client = None

    async def _init_sdk(self) -> None:
        """Initialize the SDK client in a thread (crypto operations)."""
        if not self._config.is_configured:
            logger.warning("Coinbase API credentials not configured")
            return

        def _create():
            from coinbase.rest import RESTClient
            return RESTClient(
                api_key=self._config.api_key_name,
                api_secret=self._config.api_key_secret,
            )

        self._sdk_client = await asyncio.to_thread(_create)
        logger.info("Coinbase SDK client initialized")

    def _require_sdk(self):
        if self._sdk_client is None:
            raise CoinbaseAPIError(None, "SDK client not initialized (missing credentials?)")

    async def _call_sdk(self, method_name: str, *args, **kwargs):
        """Call an SDK method with retry logic."""
        self._require_sdk()
        method = getattr(self._sdk_client, method_name)

        last_error = None
        for attempt in range(MAX_RETRIES):
            try:
                result = await asyncio.to_thread(method, *args, **kwargs)
                return result
            except Exception as e:
                last_error = e
                error_str = str(e)
                # Check if retryable
                is_retryable = any(str(code) in error_str for code in RETRYABLE_STATUS_CODES)
                if not is_retryable or attempt == MAX_RETRIES - 1:
                    raise CoinbaseAPIError(None, f"{method_name} failed: {e}") from e

                backoff = RETRY_BACKOFF[attempt]
                logger.warning(
                    "Retryable error on %s (attempt %d/%d), retrying in %.1fs: %s",
                    method_name,
                    attempt + 1,
                    MAX_RETRIES,
                    backoff,
                    e,
                )
                await asyncio.sleep(backoff)

        raise CoinbaseAPIError(None, f"{method_name} failed after {MAX_RETRIES} retries") from last_error

    # --- Position methods ---

    async def list_positions(self) -> list[dict]:
        """List all open FCM futures positions."""
        result = await self._call_sdk("list_futures_positions")
        return self._normalize_positions(result)

    async def get_position(self, product_id: str) -> dict | None:
        """Get a specific futures position."""
        result = await self._call_sdk("get_futures_position", product_id=product_id)
        if result is None:
            return None
        return self._normalize_single(result, "position")

    async def get_balance_summary(self) -> dict:
        """Get futures balance summary (margin, P&L, buying power)."""
        result = await self._call_sdk("get_futures_balance_summary")
        return self._normalize_single(result, "balance_summary") or {}

    # --- Order methods ---

    async def list_open_orders(self, product_id: str | None = None) -> list[dict]:
        """List open orders, optionally filtered by product_id."""
        kwargs = {"order_status": ["OPEN"]}
        if product_id:
            kwargs["product_id"] = product_id
        result = await self._call_sdk("list_orders", **kwargs)
        return self._normalize_orders(result)

    async def create_limit_order(
        self, product_id: str, side: str, size: str, price: str
    ) -> str:
        """Create a limit GTC order (for take-profit). Returns order_id."""
        if self._dry_run:
            oid = f"dry-run-{uuid4().hex[:8]}"
            logger.info(
                "[DRY-RUN] create_limit_order: %s %s %s @ %s -> %s",
                side, size, product_id, price, oid,
            )
            return oid

        result = await self._call_sdk(
            "create_order",
            client_order_id=str(uuid4()),
            product_id=product_id,
            side=side,
            order_configuration={
                "limit_limit_gtc": {
                    "base_size": str(size),
                    "limit_price": str(price),
                }
            },
        )
        order_id = self._extract_order_id(result)
        logger.info(
            "Created limit order: %s %s %s @ %s -> %s",
            side, size, product_id, price, order_id,
        )
        return order_id

    async def create_stop_limit_order(
        self, product_id: str, side: str, size: str,
        stop_price: str, limit_price: str,
    ) -> str:
        """Create a stop-limit GTC order (for stop-loss). Returns order_id.

        The stop_direction is inferred from side: SELL stops trigger on
        price moving down, BUY stops trigger on price moving up.
        """
        stop_direction = (
            "STOP_DIRECTION_STOP_DOWN" if side == "SELL"
            else "STOP_DIRECTION_STOP_UP"
        )
        if self._dry_run:
            oid = f"dry-run-{uuid4().hex[:8]}"
            logger.info(
                "[DRY-RUN] create_stop_limit_order: %s %s %s stop@%s limit@%s -> %s",
                side, size, product_id, stop_price, limit_price, oid,
            )
            return oid

        result = await self._call_sdk(
            "create_order",
            client_order_id=str(uuid4()),
            product_id=product_id,
            side=side,
            order_configuration={
                "stop_limit_stop_limit_gtc": {
                    "base_size": str(size),
                    "stop_price": str(stop_price),
                    "limit_price": str(limit_price),
                    "stop_direction": stop_direction,
                }
            },
        )
        order_id = self._extract_order_id(result)
        logger.info(
            "Created stop-limit order: %s %s %s stop@%s limit@%s -> %s",
            side, size, product_id, stop_price, limit_price, order_id,
        )
        return order_id

    async def create_market_order(
        self, product_id: str, side: str, size: str,
    ) -> str:
        """Create a market IOC order (for soft stop execution). Returns order_id."""
        if self._dry_run:
            oid = f"dry-run-{uuid4().hex[:8]}"
            logger.info(
                "[DRY-RUN] create_market_order: %s %s %s -> %s",
                side, size, product_id, oid,
            )
            return oid

        result = await self._call_sdk(
            "create_order",
            client_order_id=str(uuid4()),
            product_id=product_id,
            side=side,
            order_configuration={
                "market_market_ioc": {
                    "base_size": str(size),
                }
            },
        )
        order_id = self._extract_order_id(result)
        logger.info(
            "Created market order: %s %s %s -> %s",
            side, size, product_id, order_id,
        )
        return order_id

    async def cancel_order(self, order_id: str) -> bool:
        """Cancel a single order. Returns True on success."""
        if self._dry_run:
            logger.info("[DRY-RUN] cancel_order: %s", order_id)
            return True

        result = await self._call_sdk("cancel_orders", order_ids=[order_id])
        results = self._extract_cancel_results(result)
        if not results:
            logger.warning("cancel_order(%s): API returned empty results", order_id)
            return False
        entry = results[0]
        success = entry.get("success", False)
        if not success:
            logger.warning(
                "cancel_order(%s) failed: %s",
                order_id, entry.get("failure_reason", entry),
            )
        return success

    async def cancel_orders(self, order_ids: list[str]) -> list[dict]:
        """Batch cancel orders. Returns per-order results."""
        if not order_ids:
            return []
        if self._dry_run:
            logger.info("[DRY-RUN] cancel_orders: %s", order_ids)
            return [{"order_id": oid, "success": True} for oid in order_ids]

        result = await self._call_sdk("cancel_orders", order_ids=order_ids)
        return self._extract_cancel_results(result)

    async def edit_order(
        self, order_id: str, price: str, size: str | None = None
    ) -> str:
        """Edit a limit GTC order (for TP adjustment). Returns new order_id."""
        if self._dry_run:
            logger.info("[DRY-RUN] edit_order: %s -> price=%s", order_id, price)
            return order_id

        kwargs = {"order_id": order_id, "price": str(price)}
        if size is not None:
            kwargs["size"] = str(size)
        result = await self._call_sdk("edit_order", **kwargs)
        # edit_order returns the updated order info
        return self._extract_order_id(result) if result else order_id

    async def get_order(self, order_id: str) -> dict | None:
        """Get order details by ID."""
        result = await self._call_sdk("get_order", order_id=order_id)
        return self._normalize_single(result, "order")

    # --- Product info ---

    async def get_product(self, product_id: str) -> dict:
        """Get product/contract specifications."""
        result = await self._call_sdk("get_product", product_id=product_id)
        if hasattr(result, "__dict__"):
            return result.__dict__
        return result if isinstance(result, dict) else {}

    async def get_product_book(self, product_id: str, limit: int = 1) -> dict:
        """Get order book for a product (bid/ask/last/spread).

        Uses the product_book endpoint which returns real bid/ask data
        for FCM futures (unlike get_product which returns empty strings).
        """
        result = await self._call_sdk(
            "get_product_book", product_id=product_id, limit=limit
        )
        return self._to_dict(result) if result else {}

    async def get_best_bid_ask(self, product_ids: list[str]) -> dict:
        """Get best bid/ask for multiple products in a single API call.

        Returns dict with 'pricebooks' list. Each entry has product_id,
        bids, and asks (L2Level objects with price and size).
        """
        result = await self._call_sdk(
            "get_best_bid_ask", product_ids=product_ids
        )
        return self._to_dict(result) if result else {}

    # --- Response normalization ---

    @staticmethod
    def _to_dict(obj: object) -> object:
        """Recursively convert SDK typed objects to plain dicts."""
        if isinstance(obj, dict):
            return {k: CoinbaseClient._to_dict(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [CoinbaseClient._to_dict(item) for item in obj]
        if hasattr(obj, "__dict__") and not isinstance(obj, type):
            return {k: CoinbaseClient._to_dict(v) for k, v in obj.__dict__.items()}
        return obj

    @staticmethod
    def _normalize_positions(result) -> list[dict]:
        """Normalize SDK position response to list of dicts."""
        if result is None:
            return []
        if hasattr(result, "positions"):
            positions = result.positions
        elif isinstance(result, dict):
            positions = result.get("positions", [])
        else:
            return []

        if positions is None or positions == "null":
            return []
        if isinstance(positions, dict):
            return [positions]
        if isinstance(positions, list):
            return [CoinbaseClient._to_dict(p) for p in positions]
        return []

    @staticmethod
    def _normalize_orders(result) -> list[dict]:
        """Normalize SDK orders response to list of dicts."""
        if result is None:
            return []
        if hasattr(result, "orders"):
            orders = result.orders
        elif isinstance(result, dict):
            orders = result.get("orders", [])
        else:
            return []

        if orders is None or orders == "null":
            return []
        if isinstance(orders, dict):
            return [orders]
        if isinstance(orders, list):
            return [CoinbaseClient._to_dict(o) for o in orders]
        return []

    @staticmethod
    def _normalize_single(result, key: str) -> dict | None:
        """Extract a single object from SDK response."""
        if result is None:
            return None
        if hasattr(result, key):
            obj = getattr(result, key)
            return CoinbaseClient._to_dict(obj)
        if isinstance(result, dict):
            return result.get(key, result)
        if hasattr(result, "__dict__"):
            return CoinbaseClient._to_dict(result)
        return None

    @staticmethod
    def _extract_order_id(result) -> str:
        """Extract order_id from create_order response.

        The SDK may return typed objects or dicts depending on version.
        Convert to plain dict first to handle both uniformly.
        """
        result = CoinbaseClient._to_dict(result)
        if isinstance(result, dict):
            if "order_id" in result:
                return result["order_id"]
            sr = result.get("success_response", {})
            if isinstance(sr, dict) and "order_id" in sr:
                return sr["order_id"]
        raise CoinbaseAPIError(None, f"Cannot extract order_id from response: {result}")

    @staticmethod
    def _extract_cancel_results(result) -> list[dict]:
        """Extract per-order results from cancel_orders response."""
        result = CoinbaseClient._to_dict(result)
        if isinstance(result, dict):
            items = result.get("results", [])
        else:
            return []

        if items is None:
            return []
        if isinstance(items, list):
            return [CoinbaseClient._to_dict(i) for i in items]
        return []
