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

# Pool-level errors: the underlying requests.Session is dead.
# Retryable AND recreating the SDK client (fresh Session) can fix these.
STALE_POOL_MARKERS = (
    "RemoteDisconnected",
    "ConnectionReset",
    "ConnectionAborted",
    "Connection aborted",
    "NewConnectionError",
    "Max retries exceeded",
)

# Network-layer errors: local DNS, routing, or host unreachable.
# Retryable (the network may come back) but recreating the SDK does NOT help --
# a fresh requests.Session uses the same OS resolver and routing table.
NETWORK_DOWN_MARKERS = (
    "NameResolutionError",
    "getaddrinfo failed",
    "ConnectionRefusedError",
)

# Back-compat: any connection-level error (pool or network).
CONNECTION_ERROR_MARKERS = STALE_POOL_MARKERS + NETWORK_DOWN_MARKERS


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
        # Serializes _recreate_sdk so concurrent tasks share a single fresh client
        # instead of racing and orphaning each other's sessions.
        self._recreate_lock = asyncio.Lock()

    async def __aenter__(self):
        await self._init_sdk()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._sdk_client is not None:
            try:
                session = getattr(self._sdk_client, "session", None)
                if session is not None:
                    session.close()
            except Exception:
                logger.warning("Failed to close SDK session on exit", exc_info=True)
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

    @staticmethod
    def _is_connection_error(error_str: str) -> bool:
        """Check if an error string indicates any connection-layer error."""
        return any(marker in error_str for marker in CONNECTION_ERROR_MARKERS)

    @staticmethod
    def _classify_connection_error(error_str: str) -> str | None:
        """Classify a connection-layer error.

        Returns "network_down" for DNS/routing failures (retry but do not
        recreate; the resolver won't behave differently with a fresh Session),
        "stale_pool" for pool-level failures (retry and recreate to get a new
        Session), or None if the error is not connection-related.

        Network-down markers are checked first because DNS failures are
        commonly wrapped in "Max retries exceeded" strings.
        """
        if any(m in error_str for m in NETWORK_DOWN_MARKERS):
            return "network_down"
        if any(m in error_str for m in STALE_POOL_MARKERS):
            return "stale_pool"
        return None

    async def _recreate_sdk(self) -> None:
        """Recreate the SDK client to get a fresh requests.Session/connection pool.

        Called when pool-level errors persist after retries (the underlying
        HTTP session has gone stale, common after 12-24h uptime). Serialized
        via _recreate_lock: if another task already recreated the client while
        this one was waiting, we return early without creating a second one.
        """
        stale_client = self._sdk_client
        async with self._recreate_lock:
            # Another task may have recreated while we waited for the lock.
            if self._sdk_client is not stale_client:
                logger.debug("SDK client already recreated by another task; reusing")
                return
            logger.warning("Recreating SDK client (stale connection pool)")
            self._sdk_client = None  # Invalidate before recreation attempt
            try:
                await self._init_sdk()
            except Exception:
                logger.error("Failed to recreate SDK client", exc_info=True)
                raise
            if self._sdk_client is None:
                raise CoinbaseAPIError(
                    None, "SDK recreation produced no client (credentials unconfigured?)"
                )
            # Close old session's connection pool (best-effort)
            if stale_client is not None:
                try:
                    session = getattr(stale_client, "session", None)
                    if session is not None:
                        session.close()
                        logger.debug("Closed old SDK session")
                except Exception:
                    logger.warning("Failed to close old SDK session", exc_info=True)

    async def _call_sdk(self, method_name: str, *args, **kwargs):
        """Call an SDK method with retry logic.

        Retries on HTTP status codes (429, 5xx) and connection-level errors
        (RemoteDisconnected, DNS failures, etc.). If connection errors
        persist after all retries, recreates the SDK client to get a fresh
        connection pool and retries once more.
        """
        self._require_sdk()

        last_error = None
        last_error_kind: str | None = None
        for attempt in range(MAX_RETRIES):
            try:
                # Re-resolve method each attempt in case _sdk_client was swapped
                method = getattr(self._sdk_client, method_name)
                result = await asyncio.to_thread(method, *args, **kwargs)
                return result
            except Exception as e:
                last_error = e
                error_str = str(e)

                last_error_kind = self._classify_connection_error(error_str)
                is_connection_err = last_error_kind is not None
                is_retryable_status = any(str(code) in error_str for code in RETRYABLE_STATUS_CODES)
                is_retryable = is_connection_err or is_retryable_status

                if not is_retryable or attempt == MAX_RETRIES - 1:
                    break  # Fall through to stale-pool recovery below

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

        # Only recreate the SDK for stale-pool errors. For network-down errors
        # (DNS/routing) a fresh Session uses the same resolver and would just
        # fail again; let the caller surface the error and retry on the next
        # poll cycle instead of thrashing.
        if last_error_kind == "stale_pool":
            try:
                await self._recreate_sdk()
                method = getattr(self._sdk_client, method_name)
                result = await asyncio.to_thread(method, *args, **kwargs)
                logger.info("SDK call %s succeeded after client recreation", method_name)
                return result
            except Exception as e:
                raise CoinbaseAPIError(
                    None,
                    f"{method_name} failed after client recreation: {e}",
                ) from e

        raise CoinbaseAPIError(
            None, f"{method_name} failed after {MAX_RETRIES} retries: {last_error}"
        ) from last_error

    # --- Position methods ---

    async def list_positions(self) -> list[dict]:
        """List all open FCM futures positions."""
        result = await self._call_sdk("list_futures_positions")
        return self._normalize_positions(result)

    async def get_position(self, product_id: str) -> dict | None:
        """Get a specific futures position. Returns None if flat.

        The Coinbase SDK throws TypeError when the position is flat because
        it tries FCMPosition(**None). We catch this and return None so
        callers can reliably distinguish "position exists" from "flat".
        """
        try:
            result = await self._call_sdk("get_futures_position", product_id=product_id)
        except CoinbaseAPIError as exc:
            if "must be a mapping" in str(exc) or "NoneType" in str(exc):
                logger.debug("Position %s is flat (SDK returned None)", product_id)
                return None
            raise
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

    async def create_limit_order(self, product_id: str, side: str, size: str, price: str) -> str:
        """Create a limit GTC order (for take-profit). Returns order_id."""
        if self._dry_run:
            oid = f"dry-run-{uuid4().hex[:8]}"
            logger.info(
                "[DRY-RUN] create_limit_order: %s %s %s @ %s -> %s",
                side,
                size,
                product_id,
                price,
                oid,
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
            side,
            size,
            product_id,
            price,
            order_id,
        )
        return order_id

    async def create_stop_limit_order(
        self,
        product_id: str,
        side: str,
        size: str,
        stop_price: str,
        limit_price: str,
    ) -> str:
        """Create a stop-limit GTC order (for stop-loss). Returns order_id.

        The stop_direction is inferred from side: SELL stops trigger on
        price moving down, BUY stops trigger on price moving up.
        """
        stop_direction = "STOP_DIRECTION_STOP_DOWN" if side == "SELL" else "STOP_DIRECTION_STOP_UP"
        if self._dry_run:
            oid = f"dry-run-{uuid4().hex[:8]}"
            logger.info(
                "[DRY-RUN] create_stop_limit_order: %s %s %s stop@%s limit@%s -> %s",
                side,
                size,
                product_id,
                stop_price,
                limit_price,
                oid,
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
            side,
            size,
            product_id,
            stop_price,
            limit_price,
            order_id,
        )
        return order_id

    async def create_market_order(
        self,
        product_id: str,
        side: str,
        size: str,
    ) -> str:
        """Create a market IOC order (for soft stop execution). Returns order_id."""
        if self._dry_run:
            oid = f"dry-run-{uuid4().hex[:8]}"
            logger.info(
                "[DRY-RUN] create_market_order: %s %s %s -> %s",
                side,
                size,
                product_id,
                oid,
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
            side,
            size,
            product_id,
            order_id,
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
            failure = str(entry.get("failure_reason", ""))
            # UNKNOWN_CANCEL_ORDER: order in terminal state (filled/expired).
            # Treat as success so callers proceed to position verification
            # rather than aborting the cancel-replace flow.
            # Match exact reason only -- broad "UNKNOWN" match could mask
            # real failures like UNKNOWN_ERROR (transient server issue).
            if failure == "UNKNOWN_CANCEL_ORDER":
                logger.warning(
                    "cancel_order(%s): %s (treating as terminal state)",
                    order_id,
                    failure,
                )
                return True
            logger.warning(
                "cancel_order(%s) failed: %s",
                order_id,
                failure or entry,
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

    async def edit_order(self, order_id: str, price: str, size: str | None = None) -> str:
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
        result = await self._call_sdk("get_product_book", product_id=product_id, limit=limit)
        return self._to_dict(result) if result else {}

    async def get_best_bid_ask(self, product_ids: list[str]) -> dict:
        """Get best bid/ask for multiple products in a single API call.

        Returns dict with 'pricebooks' list. Each entry has product_id,
        bids, and asks (L2Level objects with price and size).
        """
        result = await self._call_sdk("get_best_bid_ask", product_ids=product_ids)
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
