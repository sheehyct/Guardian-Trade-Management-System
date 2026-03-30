"""
WebSocket listener for Tradier account events.
Detects new position fills and triggers exit rule attachment.

Key responsibilities:
- Maintain persistent WebSocket connection to Tradier account stream
- Detect order fill events (status: "filled")
- Distinguish between manual entry fills and GUARDIAN's own exit fills
- Handle connection drops with automatic reconnection
"""

import asyncio
import contextlib
import json
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import websockets

from guardian.config import GuardianConfig
from guardian.market_hours import ET, compute_flatten_time

logger = logging.getLogger("guardian.monitor")

_INITIAL_BACKOFF = 5
_MAX_BACKOFF = 60
_KEEPALIVE_TIMEOUT = 90  # seconds -- Tradier sessions expire after 5 min idle


class AccountMonitor:
    """Monitors Tradier account for fill events via WebSocket."""

    def __init__(self, config: GuardianConfig, tradier_client, on_fill_callback,
                 exit_manager=None, health_check=None, on_managed_fill=None):
        self.config = config
        self.client = tradier_client  # Used to create streaming sessions
        self.on_fill = on_fill_callback  # async callable
        self.on_managed_fill = on_managed_fill  # optional async callable for exit fills
        self.exit_manager = exit_manager
        self.health_check = health_check
        self._managed_order_ids: set[int] = set()
        self._running = False
        self._ws = None
        self._eod_task: asyncio.Task | None = None
        self._flattened_date: date | None = None

    def register_managed_order(self, order_id: int):
        """Register an order ID as belonging to GUARDIAN (don't re-process)."""
        self._managed_order_ids.add(order_id)

    async def start(self):
        """Start monitoring. Runs WebSocket listener and optionally EOD scheduler."""
        self._running = True
        if self.config.exit_rules.eod_flatten:
            if self.exit_manager is None:
                logger.error(
                    "EOD flatten is enabled in config but exit_manager is None -- "
                    "EOD flatten will NOT run"
                )
            else:
                self._eod_task = asyncio.create_task(
                    self._eod_flatten_scheduler(), name="eod-flatten"
                )
        try:
            await self._connect_and_listen()
        finally:
            if self._eod_task and not self._eod_task.done():
                self._eod_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._eod_task

    async def stop(self):
        """Stop monitoring."""
        self._running = False
        if self._ws:
            await self._ws.close()

    def _safe_health_update(self, **kwargs):
        """Update health check, suppressing write errors so they never disrupt
        the WebSocket message loop or reconnection logic."""
        if not self.health_check:
            return
        try:
            self.health_check.update(**kwargs)
        except Exception:
            logger.exception("Health check update failed (non-fatal): %s", kwargs)

    async def _reconnect_delay(self, seconds: float):
        """Sleep before reconnection attempt. Separate method for testability."""
        await asyncio.sleep(seconds)

    async def _connect_and_listen(self):
        """Main WebSocket loop with reconnection logic."""
        if self.config.dry_run:
            logger.info("DRY-RUN mode: WebSocket monitor idle (no real connection)")
            while self._running:
                await asyncio.sleep(1)
            return

        backoff = _INITIAL_BACKOFF

        while self._running:
            try:
                session_id = await self.client.create_account_session()
                uri = f"{self.config.tradier.effective_ws_url}/v1/accounts/events"

                async with websockets.connect(uri) as ws:
                    self._ws = ws
                    payload = json.dumps(
                        {
                            "events": ["order"],
                            "sessionid": session_id,
                            "excludeAccounts": [],
                        }
                    )
                    await ws.send(payload)
                    logger.info("Connected to Tradier account stream")
                    backoff = _INITIAL_BACKOFF  # reset on successful connection
                    self._safe_health_update(
                        status="running", websocket_connected=True
                    )

                    while True:
                        try:
                            message = await asyncio.wait_for(
                                ws.recv(), timeout=_KEEPALIVE_TIMEOUT
                            )
                        except asyncio.TimeoutError:
                            # No message within timeout -- send keepalive ping
                            try:
                                pong = await ws.ping()
                                await asyncio.wait_for(pong, timeout=10)
                                logger.debug("WebSocket keepalive ping/pong OK")
                            except Exception:
                                logger.warning(
                                    "WebSocket keepalive failed -- reconnecting"
                                )
                                break
                            continue
                        try:
                            event = json.loads(message)
                        except (json.JSONDecodeError, TypeError):
                            logger.warning("Malformed WebSocket message: %s", message)
                            continue
                        await self._handle_event(event)

            except websockets.ConnectionClosed:
                self._safe_health_update(websocket_connected=False)
                if not self._running:
                    break
                logger.warning(
                    "WebSocket disconnected, reconnecting in %ds...", backoff
                )
                await self._reconnect_delay(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF)

            except Exception:
                self._safe_health_update(websocket_connected=False)
                if not self._running:
                    break
                logger.exception(
                    "Stream error, reconnecting in %ds...", backoff
                )
                await self._reconnect_delay(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF)

    async def _enrich_event(self, event: dict) -> dict:
        """Enrich a WebSocket event with full order details from REST API.

        WebSocket events are minimal notifications that may lack fields like
        option_symbol. Fetching the full order ensures downstream consumers
        get complete data.
        """
        order_id = event.get("id")
        try:
            order_detail = await self.client.get_order(order_id)
            # Merge: REST fields as base, WS event fields override
            enriched = {**order_detail, **event}
            return enriched
        except Exception:
            logger.warning(
                "Failed to enrich fill event for order %s -- "
                "proceeding with raw WebSocket data",
                order_id,
            )
            return event

    async def _handle_event(self, event: dict):
        """Process account event."""
        if event.get("event") != "order":
            return

        order_id = event.get("id")
        status = event.get("status")

        # Check if this is one of GUARDIAN's own exit orders
        if order_id in self._managed_order_ids:
            if status == "filled":
                logger.info(
                    "GUARDIAN exit order %s filled @ %s",
                    order_id,
                    event.get("avg_fill_price"),
                )
                if self.on_managed_fill:
                    try:
                        enriched = await self._enrich_event(event)
                        await self.on_managed_fill(enriched)
                    except Exception:
                        logger.exception(
                            "on_managed_fill callback failed for order %s",
                            order_id,
                        )
            return

        # New fill detected — this is the trader's manual entry
        if status == "filled":
            enriched = await self._enrich_event(event)
            logger.info(
                "NEW FILL DETECTED: Order %s filled %s @ %s (%s)",
                order_id,
                enriched.get("exec_quantity"),
                enriched.get("avg_fill_price"),
                enriched.get("option_symbol") or enriched.get("symbol"),
            )
            self._safe_health_update(
                last_fill_time=datetime.now(ZoneInfo("UTC")).isoformat(),
                last_fill_symbol=enriched.get("option_symbol") or enriched.get("symbol"),
            )
            try:
                await self.on_fill(enriched)
            except Exception:
                logger.exception(
                    "CRITICAL: on_fill callback failed for order %s -- "
                    "position may not have exit orders attached",
                    order_id,
                )

    # -- EOD flatten scheduler -----------------------------------------------

    async def _eod_flatten_scheduler(self):
        """Background task that fires EOD flatten once per day at the configured time."""
        logger.info(
            "EOD flatten scheduler started (configured time: %s ET)",
            self.config.exit_rules.eod_flatten_time,
        )

        while self._running:
            now_et = datetime.now(ET)
            today = now_et.date()

            flatten_dt = compute_flatten_time(
                self.config.exit_rules.eod_flatten_time, today
            )

            if flatten_dt is None:
                logger.debug("EOD scheduler: market closed today (%s)", today)
                await self._sleep_until_tomorrow()
                continue

            if self._flattened_date == today:
                logger.debug("EOD scheduler: already flattened today (%s)", today)
                await self._sleep_until_tomorrow()
                continue

            if now_et >= flatten_dt:
                logger.warning(
                    "EOD flatten time %s ET already passed (now %s) -- "
                    "attempting emergency flatten",
                    self.config.exit_rules.eod_flatten_time,
                    now_et.strftime("%H:%M:%S"),
                )
                try:
                    await self.exit_manager.flatten_all()
                except Exception:
                    logger.exception(
                        "EOD emergency flatten raised an unhandled exception"
                    )
                self._flattened_date = today
                await self._sleep_until_tomorrow()
                continue

            sleep_seconds = (flatten_dt - now_et).total_seconds()
            logger.info(
                "EOD flatten scheduled for %s (in %.0f seconds)",
                flatten_dt.strftime("%H:%M ET"),
                sleep_seconds,
            )
            await asyncio.sleep(sleep_seconds)

            if not self._running:
                break

            logger.info("EOD FLATTEN FIRING at %s", datetime.now(ET).strftime("%H:%M:%S ET"))
            try:
                await self.exit_manager.flatten_all()
            except Exception:
                logger.exception(
                    "EOD flatten raised an unhandled exception -- "
                    "some positions may not have been closed"
                )
            self._flattened_date = today

            await self._sleep_until_tomorrow()

        logger.info("EOD flatten scheduler stopped")

    async def _sleep_until_tomorrow(self) -> None:
        """Sleep until 07:00 ET next day (well before market open)."""
        now_et = datetime.now(ET)
        tomorrow_morning = (now_et + timedelta(days=1)).replace(
            hour=7, minute=0, second=0, microsecond=0,
        )
        sleep_seconds = max((tomorrow_morning - now_et).total_seconds(), 0)
        logger.debug(
            "EOD scheduler: sleeping %.0f seconds until %s",
            sleep_seconds,
            tomorrow_morning.strftime("%Y-%m-%d %H:%M ET"),
        )
        await asyncio.sleep(sleep_seconds)
