"""
Tradier REST API client for GUARDIAN.

Async HTTP client using httpx for all Tradier REST interactions:
session creation, position/order queries, OCO bracket placement, order cancellation.
"""

import asyncio
import logging
from types import TracebackType

import httpx

from guardian.config import TradierConfig

logger = logging.getLogger("guardian.tradier")


class TradierAPIError(Exception):
    """Raised on permanent Tradier API errors (401, 400, etc.)."""

    def __init__(self, status_code: int, detail: str = ""):
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"Tradier API error {status_code}: {detail}")


_MAX_RETRIES = 3
_RETRY_BACKOFF = [1, 2, 4]  # seconds
_RETRYABLE_STATUS = {429, 503}


class TradierClient:
    """Async Tradier REST API client."""

    def __init__(self, config: TradierConfig, dry_run: bool = False):
        self.config = config
        self.dry_run = dry_run
        self._client: httpx.AsyncClient | None = None

    # -- context manager -------------------------------------------------

    async def __aenter__(self) -> "TradierClient":
        self._client = httpx.AsyncClient(
            base_url=self.config.effective_base_url,
            headers={
                "Authorization": f"Bearer {self.config.api_token}",
                "Accept": "application/json",
            },
            timeout=30.0,
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    # -- public API ------------------------------------------------------

    async def create_account_session(self) -> str:
        """Create an account-events streaming session.

        POST /v1/accounts/events/session
        Returns the session_id string.
        """
        data = await self._request("POST", "/v1/accounts/events/session")
        if data.get("dry_run"):
            return "dry-run-session-id"
        return data["stream"]["sessionid"]

    async def create_market_session(self) -> str:
        """Create a market-events streaming session.

        POST /v1/markets/events/session
        Returns the session_id string.
        """
        data = await self._request("POST", "/v1/markets/events/session")
        if data.get("dry_run"):
            return "dry-run-session-id"
        return data["stream"]["sessionid"]

    async def get_quote(self, symbol: str) -> dict:
        """Fetch a market quote. Read-only -- works even in dry-run mode."""
        data = await self._request(
            "GET", "/v1/markets/quotes",
            skip_dry_run=True,
            params={"symbols": symbol},
        )
        quotes = data.get("quotes", {})
        quote = quotes.get("quote", {})
        # Tradier wraps single items in dict, multiple in list
        if isinstance(quote, list):
            return quote[0]
        return quote

    async def get_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """Fetch batch market quotes. Read-only -- works even in dry-run mode.

        Returns a dict keyed by symbol, e.g. {"SPY260...": {quote}, ...}.
        Symbols that return no data are omitted from the result.
        """
        if not symbols:
            return {}
        data = await self._request(
            "GET", "/v1/markets/quotes",
            skip_dry_run=True,
            params={"symbols": ",".join(symbols)},
        )
        quotes = data.get("quotes", {})
        raw = quotes.get("quote", {})
        # Normalize: single dict -> list
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return {}
        return {q["symbol"]: q for q in raw if "symbol" in q}

    async def get_positions(self) -> list[dict]:
        """Fetch current account positions.

        GET /v1/accounts/{account_id}/positions
        Tradier returns ``{"positions": "null"}`` when there are none.
        """
        path = f"/v1/accounts/{self.config.account_id}/positions"
        data = await self._request("GET", path)

        positions = data.get("positions")
        if not positions or positions == "null":
            return []

        raw = positions.get("position", [])
        # Tradier wraps a single position in a dict instead of a list
        if isinstance(raw, dict):
            return [raw]
        return raw

    async def get_orders(self) -> list[dict]:
        """Fetch current account orders.

        GET /v1/accounts/{account_id}/orders
        """
        path = f"/v1/accounts/{self.config.account_id}/orders"
        data = await self._request("GET", path)

        orders = data.get("orders")
        if not orders or orders == "null":
            return []

        raw = orders.get("order", [])
        if isinstance(raw, dict):
            return [raw]
        return raw

    async def get_order(self, order_id: int) -> dict:
        """Fetch a single order by ID.

        GET /v1/accounts/{account_id}/orders/{order_id}
        """
        path = f"/v1/accounts/{self.config.account_id}/orders/{order_id}"
        data = await self._request("GET", path)
        return data.get("order", data)

    async def place_oco_order(
        self,
        option_symbol: str,
        quantity: int,
        profit_limit_price: float,
        stop_price: float,
    ) -> dict:
        """Submit an OCO bracket exit order.

        POST /v1/accounts/{account_id}/orders
        Uses indexed keys per Tradier OCO spec.
        """
        path = f"/v1/accounts/{self.config.account_id}/orders"
        form_data = {
            "class": "oco",
            "duration[0]": "day",
            "type[0]": "limit",
            "price[0]": str(profit_limit_price),
            "option_symbol[0]": option_symbol,
            "side[0]": "sell_to_close",
            "quantity[0]": str(quantity),
            "duration[1]": "day",
            "type[1]": "stop",
            "stop[1]": str(stop_price),
            "option_symbol[1]": option_symbol,
            "side[1]": "sell_to_close",
            "quantity[1]": str(quantity),
        }
        return await self._request("POST", path, data=form_data)

    async def place_option_order(
        self,
        option_symbol: str,
        side: str,
        quantity: int,
        order_type: str = "limit",
        price: float | None = None,
        duration: str = "day",
    ) -> dict:
        """Submit a single-leg option order.

        POST /v1/accounts/{account_id}/orders
        General-purpose method for buy_to_open, sell_to_close, etc.
        Used by AtlasBridge to mirror ATLAS entries.
        """
        path = f"/v1/accounts/{self.config.account_id}/orders"
        form_data = {
            "class": "option",
            "option_symbol": option_symbol,
            "side": side,
            "quantity": str(quantity),
            "type": order_type,
            "duration": duration,
        }
        if price is not None and order_type == "limit":
            form_data["price"] = str(price)
        return await self._request("POST", path, data=form_data)

    async def place_market_order(
        self,
        option_symbol: str,
        quantity: int,
        side: str = "sell_to_close",
    ) -> dict:
        """Submit a single-leg market order to close an option position.

        POST /v1/accounts/{account_id}/orders
        Used by EOD flatten to close positions at market price.
        """
        path = f"/v1/accounts/{self.config.account_id}/orders"
        form_data = {
            "class": "option",
            "option_symbol": option_symbol,
            "side": side,
            "quantity": str(quantity),
            "type": "market",
            "duration": "day",
        }
        return await self._request("POST", path, data=form_data)

    async def place_stop_order(
        self,
        option_symbol: str,
        quantity: int,
        stop_price: float,
        side: str = "sell_to_close",
    ) -> dict:
        """Submit a single-leg stop order for an option position.

        POST /v1/accounts/{account_id}/orders
        Used by TrailingStopManager to place/replace trailing stop orders.
        """
        path = f"/v1/accounts/{self.config.account_id}/orders"
        form_data = {
            "class": "option",
            "option_symbol": option_symbol,
            "side": side,
            "quantity": str(quantity),
            "type": "stop",
            "stop": str(stop_price),
            "duration": "day",
        }
        return await self._request("POST", path, data=form_data)

    async def cancel_order(self, order_id: int) -> bool:
        """Cancel an order.

        DELETE /v1/accounts/{account_id}/orders/{order_id}
        Returns True on success.
        """
        path = f"/v1/accounts/{self.config.account_id}/orders/{order_id}"
        await self._request("DELETE", path)
        return True

    # -- internal --------------------------------------------------------

    async def _request(self, method: str, path: str, *, skip_dry_run: bool = False, **kwargs) -> dict:
        """Central HTTP request method with retry and dry-run support."""
        if self.dry_run and not skip_dry_run:
            logger.info("[DRY-RUN] %s %s %s", method, path, kwargs)
            return {"dry_run": True, "method": method, "path": path}

        if self._client is None:
            raise RuntimeError(
                "TradierClient is not initialised — use `async with TradierClient(...) as c:`"
            )

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES):
            try:
                resp = await self._client.request(method, path, **kwargs)

                # Permanent errors — raise immediately
                if resp.status_code in (400, 401, 403, 404, 422):
                    raise TradierAPIError(resp.status_code, resp.text)

                # Retryable errors
                if resp.status_code in _RETRYABLE_STATUS:
                    wait = _RETRY_BACKOFF[attempt]
                    logger.warning(
                        "Retryable %s on %s %s — retry %d/%d in %ds",
                        resp.status_code,
                        method,
                        path,
                        attempt + 1,
                        _MAX_RETRIES,
                        wait,
                    )
                    last_exc = TradierAPIError(resp.status_code, resp.text)
                    await asyncio.sleep(wait)
                    continue

                resp.raise_for_status()
                return resp.json()

            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                wait = _RETRY_BACKOFF[attempt]
                logger.warning(
                    "%s on %s %s — retry %d/%d in %ds",
                    type(exc).__name__,
                    method,
                    path,
                    attempt + 1,
                    _MAX_RETRIES,
                    wait,
                )
                last_exc = exc
                await asyncio.sleep(wait)

        # Exhausted retries
        raise last_exc  # type: ignore[misc]
