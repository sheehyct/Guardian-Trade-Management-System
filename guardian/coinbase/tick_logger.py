"""
Read-only Coinbase WebSocket tick logger (Phase 1, GUARDIAN-26).

Subscribes to the Coinbase Advanced Trade WebSocket, enqueues every ticker
message from the SDK's background thread, and writes JSONL lines tagged with
market-regime features to ``output_dir/{product_id}_{YYYY-MM-DD}.jsonl``.
Files rotate at UTC midnight.

Architecture:

    WS thread (SDK)           asyncio event loop
    ---------------           ------------------
    on_message(str)  --->  queue.put_nowait
                           (via loop.call_soon_threadsafe)

                           drain_loop:
                             msg = await queue.get()
                             tick = parse(msg)
                             regime = tagger.tag(tick)
                             file.write(json.dumps({...regime}) + "\n")

The WS thread NEVER awaits. The drain loop NEVER blocks on I/O beyond the
queue itself. Queue overflows are logged and ticks are dropped -- better to
miss a few ticks than to crash the live event loop with backpressure.

Feature-flagged off by default (see :class:`TickLoggerConfig`). When enabled,
this runs as a parallel task wired up by ``scripts/run_coinbase_guardian.py``;
it does NOT feed any trading decision path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, TextIO

from guardian.coinbase.config import CoinbaseApiConfig, TickLoggerConfig
from guardian.coinbase.regime_tagger import RegimeTagger, ThresholdLookup

if TYPE_CHECKING:  # pragma: no cover - typing only
    from coinbase.websocket import WSClient

logger = logging.getLogger("guardian.coinbase.tick_logger")


class TickLogger:
    """WSClient-backed JSONL tick observer with regime tagging.

    The logger is idempotent -- ``start`` and ``stop`` are safe to call
    multiple times. When no product IDs are supplied, ``start`` is a no-op.
    """

    def __init__(
        self,
        config: TickLoggerConfig,
        api_config: CoinbaseApiConfig,
        product_ids: list[str] | None = None,
        ws_client_factory=None,
        tagger: RegimeTagger | None = None,
        threshold_lookup: ThresholdLookup | None = None,
    ) -> None:
        """Construct the logger.

        ``product_ids`` overrides ``config.product_ids`` so the caller can
        derive the list from active positions or a CLI flag. ``ws_client_factory``
        is injected by tests to supply a fake WSClient; production defers to
        :meth:`_default_ws_factory`. ``threshold_lookup`` is a per-product
        regime-threshold resolver (Phase 1.6) -- ignored when ``tagger`` is
        supplied directly by the caller.
        """
        self._config = config
        self._api = api_config
        self._product_ids: list[str] = list(product_ids or config.product_ids or [])
        self._ws_client_factory = ws_client_factory or self._default_ws_factory
        self._tagger = tagger or RegimeTagger(threshold_lookup=threshold_lookup)

        self._ws: WSClient | None = None
        self._queue: asyncio.Queue[str] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._drain_task: asyncio.Task | None = None
        self._stale_monitor_task: asyncio.Task | None = None
        self._running = False
        self._started_at: float | None = None
        self._last_tick_ts: float | None = None

        # Stale-warning suppression: records the _last_tick_ts value at the
        # time we most recently warned. While it remains equal to the current
        # _last_tick_ts the stream is still in the same gap; we suppress the
        # repeat warning. When a tick arrives _last_tick_ts changes, so the
        # next gap produces a fresh single warning.
        self._stale_warning_issued_for_ts: float | None = None
        # Separate flag for the "zero-tick since start" path: _last_tick_ts
        # is None in that case so timestamp-based suppression cannot work.
        self._zero_tick_warning_issued: bool = False

        # Visibility counters. Each "silent drop" path bumps a dedicated
        # counter so operators can reconcile emitted vs expected tick count.
        self._emitted_count = 0
        self._dropped_count = 0  # queue overflow
        self._parse_failure_count = 0  # non-JSON / unparseable WS payload
        self._schema_drop_count = 0  # ticker missing required fields
        self._ts_fallback_count = 0  # WS timestamp unparseable, used wall clock
        self._write_failure_count = 0  # JSONL I/O error
        self._late_tick_count = 0  # tick timestamp landed in a finalized bar

        # product_id -> (utc_date, open text file handle)
        self._file_handles: dict[str, tuple[date, TextIO]] = {}

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._running:
            return
        if not self._product_ids:
            logger.info("Tick logger: no product_ids resolved; not starting")
            return
        if not self._api.is_configured:
            logger.warning("Tick logger: API credentials missing; not starting")
            return

        self._running = True
        self._started_at = time.monotonic()
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=self._config.queue_maxsize)
        self._config.output_dir.mkdir(parents=True, exist_ok=True)

        logger.info(
            "Tick logger starting: products=%s channels=%s output=%s",
            self._product_ids,
            self._config.channels,
            self._config.output_dir,
        )

        try:
            self._ws = await asyncio.to_thread(self._build_ws_client)
            await asyncio.to_thread(self._open_ws_and_subscribe)
        except Exception:
            logger.exception("Tick logger: failed to connect WSClient; aborting start")
            self._running = False
            await self._close_ws()
            return

        self._drain_task = asyncio.create_task(self._drain_loop(), name="tick-logger-drain")
        self._stale_monitor_task = asyncio.create_task(
            self._stale_monitor_loop(), name="tick-logger-stale-monitor"
        )

    async def stop(self) -> None:
        if not self._running:
            return

        # Close the WS first so the background thread stops emitting messages.
        # Any message already scheduled via call_soon_threadsafe will still
        # land on the queue; the yield below flushes those scheduled callbacks.
        await self._close_ws()
        await asyncio.sleep(0)

        # Flip the running flag AFTER the WS is closed and pending callbacks
        # have run. That way the drain loop's `while self._running` exits on
        # its next iteration and any in-flight messages still get processed.
        self._running = False

        if self._stale_monitor_task is not None:
            self._stale_monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stale_monitor_task
            self._stale_monitor_task = None

        # Give the drain task up to 2s to empty the queue naturally before
        # cancelling it. Under normal shutdown this is where most messages
        # flush through.
        if self._drain_task is not None:
            try:
                await asyncio.wait_for(self._drain_task, timeout=2.0)
            except asyncio.TimeoutError:
                self._drain_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._drain_task
            except asyncio.CancelledError:
                pass
            self._drain_task = None

        # Residual drain for the narrow window where a message was queued
        # between drain-loop exit and here.
        residual = 0
        if self._queue is not None:
            while not self._queue.empty():
                try:
                    msg = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                try:
                    self._process_message(msg)
                    residual += 1
                except Exception:
                    logger.exception("Tick logger: residual message processing failed")
        self._queue = None

        for _, handle in self._file_handles.values():
            try:
                handle.close()
            except Exception:  # pragma: no cover - best effort
                logger.warning("Tick logger: failed to close file handle", exc_info=True)
        self._file_handles.clear()

        # Refresh late-tick count from the tagger (it owns its own counter).
        self._late_tick_count = self._tagger.late_tick_count

        logger.info(
            "Tick logger stopped: emitted=%d dropped=%d residual=%d "
            "parse_failures=%d schema_drops=%d ts_fallbacks=%d "
            "write_failures=%d late_ticks=%d",
            self._emitted_count,
            self._dropped_count,
            residual,
            self._parse_failure_count,
            self._schema_drop_count,
            self._ts_fallback_count,
            self._write_failure_count,
            self._late_tick_count,
        )

    # ------------------------------------------------------------------ WSClient

    def _default_ws_factory(self, on_message, on_open, on_close):
        """Production WSClient constructor, kept private so tests can swap it."""
        from coinbase.websocket import WSClient

        return WSClient(
            api_key=self._api.api_key_name,
            api_secret=self._api.api_key_secret,
            on_message=on_message,
            on_open=on_open,
            on_close=on_close,
            retry=True,
            verbose=False,
        )

    def _build_ws_client(self):
        return self._ws_client_factory(
            on_message=self._on_message_threadsafe,
            on_open=self._on_open,
            on_close=self._on_close,
        )

    def _open_ws_and_subscribe(self) -> None:
        assert self._ws is not None
        self._ws.open()
        self._ws.subscribe(self._product_ids, self._config.channels)

    async def subscribe_additional(self, product_ids: list[str]) -> None:
        """Add more products to the WS subscription at runtime.

        Used by the event loop when a new position is adopted after startup,
        so we capture ticks for managed positions opened mid-session. No-op
        if the logger isn't running or every requested product is already
        subscribed. Failures log and return; the caller must not depend on
        this succeeding for correctness of the decision loop.
        """
        if not self._running or self._ws is None:
            return
        new_products = [p for p in product_ids if p and p not in self._product_ids]
        if not new_products:
            return
        try:
            await asyncio.to_thread(self._ws.subscribe, new_products, list(self._config.channels))
        except Exception:
            logger.exception("Tick logger: failed to subscribe to %s", new_products)
            return
        self._product_ids.extend(new_products)
        logger.info("Tick logger: subscribed to new products %s", new_products)

    async def _close_ws(self) -> None:
        if self._ws is None:
            return
        ws, self._ws = self._ws, None
        try:
            await asyncio.to_thread(ws.close)
        except Exception:
            logger.warning("Tick logger: WSClient close raised", exc_info=True)

    # The WSClient background thread calls these directly. They MUST NOT block.
    def _on_message_threadsafe(self, msg: str) -> None:
        loop = self._loop
        queue = self._queue
        if not self._running or loop is None or queue is None:
            return
        try:
            loop.call_soon_threadsafe(self._enqueue_nowait, msg)
        except RuntimeError:
            # Loop already closed -- we're mid-shutdown; drop the message.
            return

    def _enqueue_nowait(self, msg: str) -> None:
        if self._queue is None:
            return
        try:
            self._queue.put_nowait(msg)
        except asyncio.QueueFull:
            self._dropped_count += 1
            if self._dropped_count == 1 or self._dropped_count % 100 == 0:
                logger.warning(
                    "Tick logger: queue full (maxsize=%d); dropped %d ticks so far",
                    self._config.queue_maxsize,
                    self._dropped_count,
                )

    def _on_open(self) -> None:
        logger.info("Tick logger: WS connection open")

    def _on_close(self) -> None:
        # WSClient retries itself when retry=True; this callback is informational.
        logger.info("Tick logger: WS connection closed")

    # ------------------------------------------------------------------ drain

    async def _drain_loop(self) -> None:
        assert self._queue is not None
        while self._running:
            try:
                msg = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            try:
                self._process_message(msg)
            except Exception:
                logger.exception("Tick logger: failed to process message")

    async def _stale_monitor_loop(self) -> None:
        interval = min(self._config.stale_feed_warning_seconds, 30.0)
        while self._running:
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            now = time.monotonic()
            if self._last_tick_ts is None:
                # Zero-tick stream: warn once if we have been running for more
                # than the stale window without receiving a single parseable
                # tick. Catches subscription rejects, typo'd product_ids, and
                # schema drift that silently drops every message.
                if (
                    self._started_at is not None
                    and (now - self._started_at) > self._config.stale_feed_warning_seconds
                    and not self._zero_tick_warning_issued
                ):
                    logger.warning(
                        "Tick logger: no valid ticks received in %.1fs since start "
                        "(ws_connected=%s parse_failures=%d schema_drops=%d dropped=%d)",
                        now - self._started_at,
                        self._ws is not None,
                        self._parse_failure_count,
                        self._schema_drop_count,
                        self._dropped_count,
                    )
                    self._zero_tick_warning_issued = True
                continue

            # First tick arrived since the last zero-tick warning -- allow a
            # fresh zero-tick warning if the feed somehow returns to that
            # state later.
            self._zero_tick_warning_issued = False

            age = now - self._last_tick_ts
            if age > self._config.stale_feed_warning_seconds:
                # Suppress repeat warnings for the SAME contiguous gap.
                if self._stale_warning_issued_for_ts != self._last_tick_ts:
                    logger.warning(
                        "Tick logger: no messages for %.1fs (WSClient retry=true should reconnect)",
                        age,
                    )
                    self._stale_warning_issued_for_ts = self._last_tick_ts
            else:
                # Feed is healthy -- clear the suppression marker so the next
                # stale gap produces a fresh warning.
                self._stale_warning_issued_for_ts = None

    # ------------------------------------------------------------------ processing

    def _process_message(self, msg: str) -> None:
        try:
            data = json.loads(msg)
        except (json.JSONDecodeError, TypeError):
            self._parse_failure_count += 1
            if self._parse_failure_count == 1 or self._parse_failure_count % 100 == 0:
                preview = msg[:120] if isinstance(msg, str) else repr(type(msg))
                logger.warning(
                    "Tick logger: non-JSON/unparseable message #%d (bytes=%s): %r",
                    self._parse_failure_count,
                    len(msg) if isinstance(msg, (str, bytes)) else "?",
                    preview,
                )
            return

        channel = data.get("channel")

        # Surface control-plane frames that would otherwise be invisible.
        # "subscriptions" is an ACK showing what Coinbase thinks we subscribed
        # to; "error" is the only way we learn a subscription was rejected.
        if channel == "error":
            logger.warning("Tick logger: WS error frame: %s", data)
            return
        if channel == "subscriptions":
            logger.info("Tick logger: WS subscription state: %s", data.get("events"))
            return

        if channel not in self._config.channels:
            return

        ws_timestamp = data.get("timestamp")
        events = data.get("events") or []
        for event in events:
            if channel == "ticker":
                self._handle_ticker_event(event, ws_timestamp)
            # Other channels are collected raw for later phases; Phase 1 only
            # writes ticker lines. Hook point preserved so Phase 5 can reuse.

    def _handle_ticker_event(self, event: dict, ws_timestamp: str | None) -> None:
        for ticker in event.get("tickers") or []:
            self._write_ticker(ticker, ws_timestamp)

    def _write_ticker(self, ticker: dict, ws_timestamp: str | None) -> None:
        product_id = ticker.get("product_id")
        if not product_id:
            self._schema_drop_count += 1
            if self._schema_drop_count == 1 or self._schema_drop_count % 100 == 0:
                logger.warning(
                    "Tick logger: ticker payload missing product_id (#%d); keys=%s",
                    self._schema_drop_count,
                    sorted(ticker.keys()),
                )
            return
        if product_id not in self._product_ids:
            # Legitimate filter -- we subscribed to the right product but a
            # batch response included extra products. Stay silent.
            return

        price = _parse_float(ticker.get("price"))
        if price is None:
            self._schema_drop_count += 1
            if self._schema_drop_count == 1 or self._schema_drop_count % 100 == 0:
                logger.warning(
                    "Tick logger: ticker for %s missing/unparseable price (#%d); keys=%s",
                    product_id,
                    self._schema_drop_count,
                    sorted(ticker.keys()),
                )
            return

        bid = _parse_float(ticker.get("best_bid"))
        ask = _parse_float(ticker.get("best_ask"))
        bid_size = _parse_float(ticker.get("best_bid_quantity"))
        ask_size = _parse_float(ticker.get("best_ask_quantity"))

        ts_ms, ts_parsed = _parse_ws_timestamp_ms(ws_timestamp)
        if not ts_parsed:
            self._ts_fallback_count += 1
            if self._ts_fallback_count == 1 or self._ts_fallback_count % 100 == 0:
                logger.warning(
                    "Tick logger: WS timestamp unparseable, using wall clock (#%d): %r",
                    self._ts_fallback_count,
                    ws_timestamp,
                )

        regime = self._tagger.tag(product_id, price, ts_ms)

        record = {
            "ts_ms": ts_ms,
            "product_id": product_id,
            "price": price,
            "bid": bid,
            "ask": ask,
            "bid_size": bid_size,
            "ask_size": ask_size,
            **regime.to_dict(),
        }

        try:
            handle = self._get_file_handle(product_id, ts_ms)
            handle.write(json.dumps(record) + "\n")
            handle.flush()
        except OSError as exc:
            self._write_failure_count += 1
            if self._write_failure_count == 1 or self._write_failure_count % 100 == 0:
                logger.error(
                    "Tick logger: JSONL write failed for %s (#%d): %s",
                    product_id,
                    self._write_failure_count,
                    exc,
                )
            return

        # Only bump last_tick_ts after a successful write so the stale monitor
        # treats "WS connected but disk wedged" as a stale feed rather than a
        # healthy one.
        self._last_tick_ts = time.monotonic()
        self._emitted_count += 1

    # ------------------------------------------------------------------ factory

    @classmethod
    async def start_if_enabled(
        cls,
        config: TickLoggerConfig,
        api_config: CoinbaseApiConfig,
        client,
        *,
        dry_run: bool = False,
        disabled_by_flag: bool = False,
        threshold_lookup: ThresholdLookup | None = None,
    ) -> "TickLogger | None":
        """Gate-and-start factory used by ``scripts/run_coinbase_guardian.py``.

        Resolves product_ids from ``config.product_ids`` when set, otherwise
        from the broker's currently-open futures positions. Returns the
        started logger, or None if any gate prevents it. Never raises: a
        start-up failure must not prevent the live ratchet loop from running.
        """
        if disabled_by_flag:
            logger.info("Tick logger disabled by CLI flag")
            return None
        if not config.enabled:
            return None
        if dry_run:
            logger.info("Tick logger skipped in dry-run mode (no API connection)")
            return None
        if not api_config.is_configured:
            logger.warning("Tick logger skipped: API credentials not configured")
            return None

        product_ids = list(config.product_ids)
        if not product_ids:
            try:
                open_positions = await client.list_positions()
                product_ids = [p["product_id"] for p in open_positions if p.get("product_id")]
            except Exception:
                # Broad-catch is deliberate: we must never let an API hiccup
                # during startup abort the main ratchet loop. Log the traceback
                # so operators can tell "tick logger didn't start because the
                # API was sick" from "tick logger didn't start because no
                # positions are open."
                logger.exception("Tick logger: failed to enumerate open positions; not starting")
                return None

        if not product_ids:
            logger.info(
                "Tick logger enabled but no product_ids configured and no "
                "open positions to observe; not starting"
            )
            return None

        instance = cls(
            config=config,
            api_config=api_config,
            product_ids=product_ids,
            threshold_lookup=threshold_lookup,
        )
        try:
            await instance.start()
        except Exception:
            logger.exception("Tick logger failed to start; continuing without it")
            return None
        if not instance._running:
            # start() short-circuited internally (e.g. missing credentials
            # after we already checked -- defensive).
            return None
        return instance

    # ------------------------------------------------------------------ I/O

    def _get_file_handle(self, product_id: str, ts_ms: int) -> TextIO:
        today = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).date()
        existing = self._file_handles.get(product_id)
        if existing is not None and existing[0] == today:
            return existing[1]

        if existing is not None:
            try:
                existing[1].close()
            except Exception:  # pragma: no cover - best effort
                logger.warning(
                    "Tick logger: failed to close %s before rotation",
                    product_id,
                    exc_info=True,
                )

        path = self._config.output_dir / f"{product_id}_{today.isoformat()}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a", encoding="utf-8")
        self._file_handles[product_id] = (today, handle)
        return handle


def _parse_float(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        s = str(value).strip()
        if not s:
            return None
        return float(s)
    except (TypeError, ValueError):
        return None


def _parse_ws_timestamp_ms(ws_timestamp: str | None) -> tuple[int, bool]:
    """Parse an ISO-8601 WS timestamp into (epoch_ms, parsed).

    ``parsed`` is True when the timestamp was extracted from the payload, False
    when we fell back to the local wall clock. Callers should track fallbacks
    so a Coinbase schema change does not silently drift regime bars.
    """
    if ws_timestamp:
        try:
            # Normalize trailing "Z" to explicit UTC offset so fromisoformat
            # parses cleanly on Python < 3.11.
            cleaned = ws_timestamp.replace("Z", "+00:00")
            # Trim subsecond precision beyond microseconds (Coinbase ships
            # nanoseconds, e.g. ".39625135Z"); datetime supports 6 fractional
            # digits maximum.
            if "." in cleaned:
                head, tail = cleaned.split(".", 1)
                frac, sep, offset = tail.partition("+")
                if not sep:
                    frac, sep, offset = tail.partition("-")
                    offset = f"-{offset}" if sep else ""
                else:
                    offset = f"+{offset}"
                frac = frac[:6]
                cleaned = f"{head}.{frac}{offset}"
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000), True
        except ValueError:
            pass
    return int(time.time() * 1000), False
