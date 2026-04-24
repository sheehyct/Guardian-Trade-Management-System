"""Tests for the Phase 1 Coinbase tick logger (GUARDIAN-26).

These tests avoid touching the real ``coinbase.websocket.WSClient`` by injecting
a ``FakeWSClient`` through the logger's ``ws_client_factory`` hook. The fake
records subscriptions and exposes the captured callbacks so tests can drive
messages synchronously (the real WSClient calls ``on_message`` from its own
thread; for test purposes synchronous invocation is equivalent because the
logger hands off via ``loop.call_soon_threadsafe`` regardless).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import pytest

from guardian.coinbase.config import CoinbaseApiConfig, TickLoggerConfig
from guardian.coinbase.tick_logger import TickLogger, _parse_ws_timestamp_ms


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeWSClient:
    """Minimal WSClient stand-in used by :class:`TickLogger` tests."""

    def __init__(self, on_message=None, on_open=None, on_close=None):
        self.on_message = on_message
        self.on_open = on_open
        self.on_close = on_close
        self.opened = False
        self.closed = False
        self.subscriptions: list[tuple[list[str], list[str]]] = []

    def open(self) -> None:
        self.opened = True
        if self.on_open:
            self.on_open()

    def subscribe(self, product_ids, channels) -> None:
        self.subscriptions.append((list(product_ids), list(channels)))

    def close(self) -> None:
        self.closed = True
        if self.on_close:
            self.on_close()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def api_config():
    return CoinbaseApiConfig(
        api_key_name="organizations/test/apiKeys/k1",
        api_key_secret="-----BEGIN EC PRIVATE KEY-----\nx\n-----END EC PRIVATE KEY-----\n",
    )


@pytest.fixture
def tick_config(tmp_path) -> TickLoggerConfig:
    return TickLoggerConfig(
        enabled=True,
        channels=["ticker"],
        product_ids=[],
        output_dir=tmp_path / "tick_logs",
        queue_maxsize=100,
        stale_feed_warning_seconds=60.0,
    )


def _build_logger(tick_config, api_config, product_ids, fake_holder):
    """Build a TickLogger whose WSClient factory records the single fake into ``fake_holder['ws']``."""

    def factory(on_message, on_open, on_close):
        fake_holder["ws"] = FakeWSClient(on_message=on_message, on_open=on_open, on_close=on_close)
        return fake_holder["ws"]

    return TickLogger(
        config=tick_config,
        api_config=api_config,
        product_ids=product_ids,
        ws_client_factory=factory,
    )


def _ticker_message(
    product_id="GOL-27MAY26-CDE",
    price="4570.00",
    bid="4569.50",
    ask="4570.50",
    bid_size="3",
    ask_size="5",
    timestamp=None,
    channel="ticker",
) -> str:
    ts = timestamp or datetime(2026, 4, 15, 14, 30, 0, tzinfo=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )
    return json.dumps(
        {
            "channel": channel,
            "client_id": "",
            "timestamp": ts,
            "sequence_num": 0,
            "events": [
                {
                    "type": "update",
                    "tickers": [
                        {
                            "type": "ticker",
                            "product_id": product_id,
                            "price": price,
                            "best_bid": bid,
                            "best_ask": ask,
                            "best_bid_quantity": bid_size,
                            "best_ask_quantity": ask_size,
                        }
                    ],
                }
            ],
        }
    )


async def _wait_for(predicate, timeout=2.0, interval=0.01):
    """Poll until predicate is truthy or timeout expires."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# Lifecycle / startup guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_noop_without_product_ids(tick_config, api_config, caplog):
    caplog.set_level(logging.INFO)
    logger = TickLogger(
        config=tick_config,
        api_config=api_config,
        product_ids=[],
        ws_client_factory=lambda **kw: pytest.fail("factory should not be called"),
    )
    await logger.start()
    try:
        assert logger._running is False
        assert any("no product_ids resolved" in rec.message for rec in caplog.records)
    finally:
        await logger.stop()


@pytest.mark.asyncio
async def test_start_noop_without_credentials(tick_config, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    unconfigured_api = CoinbaseApiConfig()
    logger = TickLogger(
        config=tick_config,
        api_config=unconfigured_api,
        product_ids=["GOL-27MAY26-CDE"],
        ws_client_factory=lambda **kw: pytest.fail("factory should not be called"),
    )
    await logger.start()
    try:
        assert logger._running is False
        assert any("credentials missing" in rec.message for rec in caplog.records)
    finally:
        await logger.stop()


@pytest.mark.asyncio
async def test_start_subscribes_with_configured_channels(tick_config, api_config):
    holder = {}
    logger = _build_logger(tick_config, api_config, ["GOL-27MAY26-CDE"], holder)
    await logger.start()
    try:
        assert holder["ws"].opened is True
        assert holder["ws"].subscriptions == [(["GOL-27MAY26-CDE"], ["ticker"])]
    finally:
        await logger.stop()


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ticker_message_writes_jsonl_record(tick_config, api_config, tmp_path):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    await logger_inst.start()
    try:
        msg = _ticker_message(product_id=product, price="4570.00")
        holder["ws"].on_message(msg)

        # Wait for the drain loop to flush the line.
        expected_path = tick_config.output_dir / f"{product}_2026-04-15.jsonl"
        ok = await _wait_for(lambda: expected_path.exists() and expected_path.stat().st_size > 0)
        assert ok, "JSONL file was not written in time"

        lines = expected_path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["product_id"] == product
        assert record["price"] == 4570.0
        assert record["bid"] == 4569.5
        assert record["ask"] == 4570.5
        assert record["bid_size"] == 3.0
        assert record["ask_size"] == 5.0
        # Regime tags present -- values will mostly be None on first tick.
        assert "ema9_1m" in record
        assert "atr_pct_bucket" in record
        assert record["tod_bucket"] is not None
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_non_ticker_channel_messages_are_ignored(tick_config, api_config):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    await logger_inst.start()
    try:
        # level2 payload shaped differently -- should be filtered out because
        # only "ticker" is configured.
        level2 = json.dumps(
            {
                "channel": "l2_data",
                "timestamp": "2026-04-15T14:30:00.000Z",
                "events": [{"type": "update", "updates": [{"price_level": "4570.0"}]}],
            }
        )
        holder["ws"].on_message(level2)
        # Also send a valid ticker so we have something to wait on.
        holder["ws"].on_message(_ticker_message(product_id=product))

        expected_path = tick_config.output_dir / f"{product}_2026-04-15.jsonl"
        ok = await _wait_for(lambda: expected_path.exists() and expected_path.stat().st_size > 0)
        assert ok

        lines = expected_path.read_text(encoding="utf-8").strip().splitlines()
        # Only the ticker line was recorded, not the level2 payload.
        assert len(lines) == 1
        assert json.loads(lines[0])["product_id"] == product
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_unknown_product_in_message_is_ignored(tick_config, api_config):
    holder = {}
    product = "GOL-27MAY26-CDE"
    other = "BIP-20DEC30-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    await logger_inst.start()
    try:
        holder["ws"].on_message(_ticker_message(product_id=other))
        holder["ws"].on_message(_ticker_message(product_id=product))

        expected = tick_config.output_dir / f"{product}_2026-04-15.jsonl"
        ok = await _wait_for(lambda: expected.exists() and expected.stat().st_size > 0)
        assert ok

        # Only the configured product was written.
        files = list(tick_config.output_dir.glob("*.jsonl"))
        assert len(files) == 1
        assert files[0].name == expected.name
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_malformed_json_logged_at_warning_and_skipped(tick_config, api_config, caplog):
    """Parse failures must surface at WARNING level so production logs
    (which default to INFO) catch schema drift rather than silently dropping
    every tick."""
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        holder["ws"].on_message("not-json-at-all")
        holder["ws"].on_message(_ticker_message(product_id=product))

        expected = tick_config.output_dir / f"{product}_2026-04-15.jsonl"
        ok = await _wait_for(lambda: expected.exists())
        assert ok
        lines = expected.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1  # malformed line did not produce output
        # Counter tracked and a WARNING was emitted.
        assert logger_inst._parse_failure_count == 1
        assert any(
            rec.levelno == logging.WARNING and "non-JSON" in rec.message for rec in caplog.records
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_error_channel_frame_surfaces_warning(tick_config, api_config, caplog):
    """WS error frames (e.g. auth / subscription rejected) must log a WARNING.
    The earlier channel filter silently ignored them."""
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        error_frame = json.dumps(
            {
                "channel": "error",
                "timestamp": "2026-04-15T14:30:00.000Z",
                "message": "authentication failed",
            }
        )
        holder["ws"].on_message(error_frame)
        await asyncio.sleep(0.05)  # let drain process
        assert any(
            rec.levelno == logging.WARNING and "WS error frame" in rec.message
            for rec in caplog.records
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_subscription_channel_frame_surfaces_info(tick_config, api_config, caplog):
    """WS subscription ACKs let the operator confirm what Coinbase thinks
    we subscribed to -- log at INFO so a silent subscription drift is visible."""
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.INFO, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        sub_frame = json.dumps(
            {
                "channel": "subscriptions",
                "timestamp": "2026-04-15T14:30:00.000Z",
                "events": [{"subscriptions": {"ticker": [product]}}],
            }
        )
        holder["ws"].on_message(sub_frame)
        await asyncio.sleep(0.05)
        assert any(
            rec.levelno == logging.INFO and "subscription state" in rec.message
            for rec in caplog.records
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_missing_product_id_bumps_schema_drop_counter(tick_config, api_config, caplog):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        bad_frame = json.dumps(
            {
                "channel": "ticker",
                "timestamp": "2026-04-15T14:30:00.000Z",
                "events": [
                    {
                        "type": "update",
                        "tickers": [{"price": "4570", "best_bid": "4569"}],  # no product_id
                    }
                ],
            }
        )
        holder["ws"].on_message(bad_frame)
        await asyncio.sleep(0.05)
        assert logger_inst._schema_drop_count >= 1
        assert any(
            rec.levelno == logging.WARNING and "missing product_id" in rec.message
            for rec in caplog.records
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_missing_price_bumps_schema_drop_counter(tick_config, api_config, caplog):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        bad_frame = json.dumps(
            {
                "channel": "ticker",
                "timestamp": "2026-04-15T14:30:00.000Z",
                "events": [
                    {
                        "type": "update",
                        "tickers": [{"product_id": product, "best_bid": "4569"}],  # no price
                    }
                ],
            }
        )
        holder["ws"].on_message(bad_frame)
        await asyncio.sleep(0.05)
        assert logger_inst._schema_drop_count >= 1
        assert any(
            rec.levelno == logging.WARNING and "missing/unparseable price" in rec.message
            for rec in caplog.records
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_timestamp_fallback_bumps_counter_and_logs_warning(tick_config, api_config, caplog):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        holder["ws"].on_message(_ticker_message(product_id=product, timestamp="garbage-timestamp"))
        await asyncio.sleep(0.05)
        assert logger_inst._ts_fallback_count >= 1
        assert any(
            rec.levelno == logging.WARNING and "timestamp unparseable" in rec.message
            for rec in caplog.records
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_write_failure_counter_and_error_log(tick_config, api_config, caplog, monkeypatch):
    """A disk-full / permission-denied scenario must bump a counter and log
    at ERROR level (rate-limited), without raising into the drain loop."""
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.ERROR, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        # Replace the real file handle with one whose write() raises.
        class ExplodingHandle:
            def write(self, _):
                raise OSError("disk full")

            def flush(self):
                pass

            def close(self):
                pass

            closed = False

        # Inject a pre-opened exploding handle for today's date so
        # _get_file_handle returns it directly.
        today = datetime(2026, 4, 15, tzinfo=timezone.utc).date()
        logger_inst._file_handles[product] = (today, ExplodingHandle())

        holder["ws"].on_message(_ticker_message(product_id=product))
        await asyncio.sleep(0.05)

        assert logger_inst._write_failure_count >= 1
        assert logger_inst._emitted_count == 0  # write failed -> not counted
        assert any(
            rec.levelno == logging.ERROR and "write failed" in rec.message for rec in caplog.records
        )
    finally:
        # Avoid asking stop() to close the ExplodingHandle; swap it out first.
        logger_inst._file_handles.clear()
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_stale_monitor_warns_when_no_ticks_received(
    tmp_path, api_config, caplog, monkeypatch
):
    """With `_last_tick_ts` staying None, the stale monitor must detect that
    the stream is dead-on-arrival after `stale_feed_warning_seconds` and warn."""
    cfg = TickLoggerConfig(
        enabled=True,
        channels=["ticker"],
        product_ids=[],
        output_dir=tmp_path / "tick_logs",
        queue_maxsize=100,
        stale_feed_warning_seconds=0.1,  # fires quickly for tests
    )
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(cfg, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        # No on_message calls -- stream is alive but empty. Wait past threshold.
        ok = await _wait_for(
            lambda: any(
                rec.levelno == logging.WARNING and "no valid ticks received" in rec.message
                for rec in caplog.records
            ),
            timeout=3.0,
            interval=0.05,
        )
        assert ok, "stale monitor did not warn about zero-tick stream"
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_daily_rotation_opens_new_file(tick_config, api_config):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    await logger_inst.start()
    try:
        # Day 1
        holder["ws"].on_message(
            _ticker_message(product_id=product, timestamp="2026-04-15T23:59:55.000Z")
        )
        path_day_one = tick_config.output_dir / f"{product}_2026-04-15.jsonl"
        ok = await _wait_for(lambda: path_day_one.exists() and path_day_one.stat().st_size > 0)
        assert ok

        # Day 2 (crosses UTC midnight)
        holder["ws"].on_message(
            _ticker_message(product_id=product, timestamp="2026-04-16T00:00:05.000Z")
        )
        path_day_two = tick_config.output_dir / f"{product}_2026-04-16.jsonl"
        ok = await _wait_for(lambda: path_day_two.exists() and path_day_two.stat().st_size > 0)
        assert ok

        day_one_lines = path_day_one.read_text(encoding="utf-8").strip().splitlines()
        day_two_lines = path_day_two.read_text(encoding="utf-8").strip().splitlines()
        assert len(day_one_lines) == 1
        assert len(day_two_lines) == 1
    finally:
        await logger_inst.stop()


# ---------------------------------------------------------------------------
# Backpressure + shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_queue_overflow_drops_with_warning(tmp_path, api_config, caplog):
    # Tiny queue so we hit backpressure easily.
    cfg = TickLoggerConfig(
        enabled=True,
        channels=["ticker"],
        product_ids=[],
        output_dir=tmp_path / "tick_logs",
        queue_maxsize=2,
    )
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(cfg, api_config, [product], holder)

    await logger_inst.start()
    try:
        # Pause the drain loop so the queue fills.
        drain = logger_inst._drain_task
        assert drain is not None

        caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")

        # Deliver far more ticks than the queue can hold before the drain runs.
        # _on_message_threadsafe hands off via call_soon_threadsafe; we need to
        # yield control to the loop to process the scheduled callbacks.
        for _ in range(50):
            holder["ws"].on_message(_ticker_message(product_id=product))
        # Give the event loop one pass to execute the scheduled put_nowait calls.
        await asyncio.sleep(0)
        # Drops should be recorded against the configured ceiling (only 2 fit).
        assert logger_inst._dropped_count > 0
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_stop_drains_pending_messages_and_closes_files(tick_config, api_config):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    await logger_inst.start()

    # Send a message, stop immediately; stop() must drain before exit.
    holder["ws"].on_message(_ticker_message(product_id=product))
    await asyncio.sleep(0)  # ensure the thread-safe enqueue landed
    await logger_inst.stop()

    # File closed; record present.
    expected = tick_config.output_dir / f"{product}_2026-04-15.jsonl"
    assert expected.exists()
    assert expected.read_text(encoding="utf-8").strip() != ""

    # stop() is idempotent.
    await logger_inst.stop()
    assert holder["ws"].closed is True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_parse_ws_timestamp_handles_nanosecond_precision():
    # Coinbase ships nanoseconds; datetime.fromisoformat caps at microseconds.
    ts = "2026-04-15T14:30:00.39625135Z"
    ms, parsed = _parse_ws_timestamp_ms(ts)
    expected = int(datetime(2026, 4, 15, 14, 30, 0, 396251, tzinfo=timezone.utc).timestamp() * 1000)
    assert ms == expected
    assert parsed is True


def test_parse_ws_timestamp_falls_back_to_wall_clock_on_junk():
    ms, parsed = _parse_ws_timestamp_ms("not-a-timestamp")
    # Just assert we got a plausibly-recent epoch-ms integer rather than raising.
    assert isinstance(ms, int)
    assert ms > 1_000_000_000_000
    assert parsed is False


def test_parse_ws_timestamp_falls_back_when_timestamp_is_none():
    ms, parsed = _parse_ws_timestamp_ms(None)
    assert isinstance(ms, int)
    assert parsed is False


def test_parse_ws_timestamp_accepts_explicit_offset():
    ts = "2026-04-15T09:30:00.123456-05:00"
    ms, parsed = _parse_ws_timestamp_ms(ts)
    expected = int(datetime(2026, 4, 15, 14, 30, 0, 123456, tzinfo=timezone.utc).timestamp() * 1000)
    assert ms == expected
    assert parsed is True


# ---------------------------------------------------------------------------
# start_if_enabled factory (gate logic + position discovery)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_if_enabled_returns_none_when_disabled_by_flag(tick_config, api_config, caplog):
    cfg = tick_config.model_copy(update={"enabled": True})
    caplog.set_level(logging.INFO, logger="guardian.coinbase.tick_logger")
    result = await TickLogger.start_if_enabled(
        cfg,
        api_config,
        client=None,
        disabled_by_flag=True,
    )
    assert result is None
    assert any("disabled by CLI flag" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_start_if_enabled_returns_none_when_disabled_in_config(tick_config, api_config):
    cfg = tick_config.model_copy(update={"enabled": False})
    result = await TickLogger.start_if_enabled(cfg, api_config, client=None)
    assert result is None


@pytest.mark.asyncio
async def test_start_if_enabled_returns_none_in_dry_run(tick_config, api_config, caplog):
    cfg = tick_config.model_copy(update={"enabled": True})
    caplog.set_level(logging.INFO, logger="guardian.coinbase.tick_logger")
    result = await TickLogger.start_if_enabled(cfg, api_config, client=None, dry_run=True)
    assert result is None
    assert any("dry-run mode" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_start_if_enabled_returns_none_without_credentials(tick_config, caplog):
    cfg = tick_config.model_copy(update={"enabled": True})
    unconfigured = CoinbaseApiConfig()
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    result = await TickLogger.start_if_enabled(cfg, unconfigured, client=None)
    assert result is None
    assert any("credentials not configured" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_start_if_enabled_uses_config_product_ids_when_set(tick_config, api_config):
    cfg = tick_config.model_copy(update={"enabled": True, "product_ids": ["GOL-27MAY26-CDE"]})

    from unittest.mock import AsyncMock, MagicMock

    client = MagicMock()
    client.list_positions = AsyncMock(
        side_effect=AssertionError("should not be called when product_ids set")
    )

    # We cannot actually let start() touch the real WSClient -- subclass
    # TickLogger with a no-op factory via monkeypatching is cleaner.
    holder = {}

    def factory(on_message, on_open, on_close):
        holder["ws"] = FakeWSClient(on_message=on_message, on_open=on_open, on_close=on_close)
        return holder["ws"]

    # Patch the default factory on the class to return our fake so start()
    # does not try to import coinbase.websocket.
    import guardian.coinbase.tick_logger as tl

    original = tl.TickLogger._default_ws_factory
    tl.TickLogger._default_ws_factory = lambda self, on_message, on_open, on_close: factory(
        on_message, on_open, on_close
    )
    try:
        inst = await tl.TickLogger.start_if_enabled(cfg, api_config, client)
    finally:
        tl.TickLogger._default_ws_factory = original

    try:
        assert inst is not None
        assert inst._product_ids == ["GOL-27MAY26-CDE"]
        client.list_positions.assert_not_called()
    finally:
        if inst is not None:
            await inst.stop()


@pytest.mark.asyncio
async def test_start_if_enabled_falls_back_to_open_positions(tick_config, api_config):
    cfg = tick_config.model_copy(update={"enabled": True, "product_ids": []})

    from unittest.mock import AsyncMock, MagicMock

    client = MagicMock()
    client.list_positions = AsyncMock(
        return_value=[
            {"product_id": "GOL-27MAY26-CDE"},
            {"product_id": "SLR-28APR26-CDE"},
        ]
    )

    holder = {}

    def factory(on_message, on_open, on_close):
        holder["ws"] = FakeWSClient(on_message=on_message, on_open=on_open, on_close=on_close)
        return holder["ws"]

    import guardian.coinbase.tick_logger as tl

    original = tl.TickLogger._default_ws_factory
    tl.TickLogger._default_ws_factory = lambda self, on_message, on_open, on_close: factory(
        on_message, on_open, on_close
    )
    try:
        inst = await tl.TickLogger.start_if_enabled(cfg, api_config, client)
    finally:
        tl.TickLogger._default_ws_factory = original

    try:
        assert inst is not None
        assert set(inst._product_ids) == {"GOL-27MAY26-CDE", "SLR-28APR26-CDE"}
        client.list_positions.assert_awaited_once()
    finally:
        if inst is not None:
            await inst.stop()


@pytest.mark.asyncio
async def test_start_if_enabled_returns_none_when_list_positions_raises(
    tick_config, api_config, caplog
):
    """If the broker API is sick at startup we must not start the logger AND
    must log a traceback so the operator can distinguish that from the
    'no open positions' path."""
    cfg = tick_config.model_copy(update={"enabled": True, "product_ids": []})
    caplog.set_level(logging.ERROR, logger="guardian.coinbase.tick_logger")

    from unittest.mock import AsyncMock, MagicMock

    client = MagicMock()
    client.list_positions = AsyncMock(side_effect=RuntimeError("API is down"))

    result = await TickLogger.start_if_enabled(cfg, api_config, client)
    assert result is None
    assert any("failed to enumerate open positions" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_start_if_enabled_returns_none_when_no_positions_found(
    tick_config, api_config, caplog
):
    cfg = tick_config.model_copy(update={"enabled": True, "product_ids": []})
    caplog.set_level(logging.INFO, logger="guardian.coinbase.tick_logger")

    from unittest.mock import AsyncMock, MagicMock

    client = MagicMock()
    client.list_positions = AsyncMock(return_value=[])

    result = await TickLogger.start_if_enabled(cfg, api_config, client)
    assert result is None
    assert any("no open positions" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# Same-gap stale-warning suppression (Phase 1.5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_warning_issued_once_per_gap(tmp_path, api_config, caplog):
    """A single contiguous gap must only produce one WARNING, not one per
    monitor-iteration. Protects log readability in thin-book products."""
    cfg = TickLoggerConfig(
        enabled=True,
        channels=["ticker"],
        product_ids=[],
        output_dir=tmp_path / "tick_logs",
        queue_maxsize=100,
        stale_feed_warning_seconds=0.1,
    )
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(cfg, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        # Fake "we received a tick at some monotonic point in the past" so the
        # stale monitor takes the age-based branch (not the zero-tick branch).
        logger_inst._last_tick_ts = 0.0
        # Wait long enough for several _stale_monitor_loop iterations.
        await asyncio.sleep(0.6)
        stale_warnings = [rec for rec in caplog.records if "no messages for" in rec.message]
        # Zero-tick warnings use a different phrase and are not counted here.
        assert len(stale_warnings) == 1, (
            f"expected exactly 1 stale warning per contiguous gap, got "
            f"{len(stale_warnings)}: {[r.message for r in stale_warnings]}"
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_new_gap_after_recovery_produces_fresh_warning(tmp_path, api_config, caplog):
    """When _last_tick_ts changes value (meaning a tick arrived, starting a
    new gap from a different anchor), a fresh WARNING must fire even though
    we've already warned about the previous gap. Tests the suppression logic
    directly rather than racing real time."""
    cfg = TickLoggerConfig(
        enabled=True,
        channels=["ticker"],
        product_ids=[],
        output_dir=tmp_path / "tick_logs",
        queue_maxsize=100,
        stale_feed_warning_seconds=0.1,
    )
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(cfg, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        # Gap 1: _last_tick_ts = 0.0 is ancient -> age >> threshold, warn once.
        logger_inst._last_tick_ts = 0.0
        await asyncio.sleep(0.4)

        # Simulate "a tick arrived mid-gap" by changing _last_tick_ts to a
        # different value that is STILL ancient (so the next monitor pass
        # still sees a stale gap). The suppression marker was set to 0.0;
        # with _last_tick_ts now 1.0 the marker no longer matches, so the
        # monitor must issue a fresh warning.
        logger_inst._last_tick_ts = 1.0
        await asyncio.sleep(0.4)

        stale_warnings = [rec for rec in caplog.records if "no messages for" in rec.message]
        # Exactly 2: one per distinct _last_tick_ts anchor. Repeat iterations
        # within each anchor must NOT produce additional warnings.
        assert len(stale_warnings) == 2, (
            f"expected 2 stale warnings (one per distinct _last_tick_ts), got "
            f"{len(stale_warnings)}: {[r.message for r in stale_warnings]}"
        )
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_zero_tick_warning_issued_once(tmp_path, api_config, caplog):
    """Zero-tick-since-start should warn once, not every monitor iteration."""
    cfg = TickLoggerConfig(
        enabled=True,
        channels=["ticker"],
        product_ids=[],
        output_dir=tmp_path / "tick_logs",
        queue_maxsize=100,
        stale_feed_warning_seconds=0.1,
    )
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(cfg, api_config, [product], holder)
    caplog.set_level(logging.WARNING, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        # Leave _last_tick_ts as None (no ticks). Wait long enough for several
        # monitor iterations past the threshold.
        await asyncio.sleep(0.6)
        zero_warnings = [rec for rec in caplog.records if "no valid ticks received" in rec.message]
        assert len(zero_warnings) == 1, (
            f"expected exactly 1 zero-tick warning, got {len(zero_warnings)}"
        )
    finally:
        await logger_inst.stop()


# ---------------------------------------------------------------------------
# Dynamic subscription (Phase 1.5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscribe_additional_adds_new_product(tick_config, api_config):
    """subscribe_additional extends the WS subscription and the internal
    product_ids set so subsequent ticker messages for the new product are
    written to JSONL."""
    holder = {}
    initial_product = "GOL-27MAY26-CDE"
    new_product = "SLR-28APR26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [initial_product], holder)
    await logger_inst.start()
    try:
        assert holder["ws"].subscriptions == [([initial_product], ["ticker"])]

        await logger_inst.subscribe_additional([new_product])

        # Second subscribe call recorded on the fake WS.
        assert holder["ws"].subscriptions == [
            ([initial_product], ["ticker"]),
            ([new_product], ["ticker"]),
        ]
        assert new_product in logger_inst._product_ids

        # Ticks for the newly added product are now written.
        holder["ws"].on_message(_ticker_message(product_id=new_product))
        expected = tick_config.output_dir / f"{new_product}_2026-04-15.jsonl"
        ok = await _wait_for(lambda: expected.exists() and expected.stat().st_size > 0)
        assert ok, "new-product ticks were not written to JSONL"
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_subscribe_additional_is_noop_for_already_subscribed(tick_config, api_config):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    await logger_inst.start()
    try:
        before = list(holder["ws"].subscriptions)
        await logger_inst.subscribe_additional([product])
        # No new subscribe call emitted.
        assert holder["ws"].subscriptions == before
    finally:
        await logger_inst.stop()


@pytest.mark.asyncio
async def test_subscribe_additional_noop_when_not_running(tick_config, api_config):
    logger_inst = TickLogger(
        config=tick_config,
        api_config=api_config,
        product_ids=["GOL-27MAY26-CDE"],
    )
    # Never started; should silently no-op.
    await logger_inst.subscribe_additional(["SLR-28APR26-CDE"])
    assert "SLR-28APR26-CDE" not in logger_inst._product_ids


@pytest.mark.asyncio
async def test_subscribe_additional_logs_on_failure(tick_config, api_config, caplog):
    holder = {}
    product = "GOL-27MAY26-CDE"
    logger_inst = _build_logger(tick_config, api_config, [product], holder)
    caplog.set_level(logging.ERROR, logger="guardian.coinbase.tick_logger")
    await logger_inst.start()
    try:
        # Force the fake WS's subscribe to raise.
        def boom(*_args, **_kwargs):
            raise RuntimeError("subscribe rejected")

        holder["ws"].subscribe = boom
        await logger_inst.subscribe_additional(["SLR-28APR26-CDE"])
        assert "SLR-28APR26-CDE" not in logger_inst._product_ids
        assert any(
            rec.levelno == logging.ERROR and "failed to subscribe" in rec.message
            for rec in caplog.records
        )
    finally:
        await logger_inst.stop()
