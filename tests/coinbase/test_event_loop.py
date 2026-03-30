"""Tests for the CoinbaseEventLoop orchestrator."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.config import CoinbaseGuardianConfig
from guardian.coinbase.event_loop import CoinbaseEventLoop
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.price_feed import CoinbasePriceFeed, FuturesPriceUpdate
from guardian.coinbase.ratchet_manager import RatchetManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_feed():
    feed = MagicMock(spec=CoinbasePriceFeed)
    feed.start = AsyncMock()
    feed.stop = AsyncMock()
    feed.subscribe = MagicMock()
    feed.unsubscribe = MagicMock()
    feed.set_callback = MagicMock()
    return feed


@pytest.fixture
def mock_ratchet():
    mgr = MagicMock(spec=RatchetManager)
    mgr.evaluate = MagicMock()
    mgr.shutdown = AsyncMock()
    return mgr


@pytest.fixture
def mock_detector():
    det = MagicMock(spec=PositionDetector)
    det.detect_positions = AsyncMock(return_value=[])
    det.check_order_health = AsyncMock()
    return det


@pytest.fixture
def mock_tracker(tmp_path):
    tracker = MagicMock(spec=CoinbasePositionTracker)
    tracker.get_active_positions = MagicMock(return_value=[])
    tracker.get_all_positions = MagicMock(return_value={})
    tracker.get_position = MagicMock(return_value=None)
    tracker.persist = MagicMock()
    tracker.remove_position = MagicMock()
    return tracker


@pytest.fixture
def event_loop_instance(coinbase_config, mock_feed, mock_ratchet, mock_detector, mock_tracker):
    return CoinbaseEventLoop(
        config=coinbase_config,
        price_feed=mock_feed,
        ratchet_manager=mock_ratchet,
        position_detector=mock_detector,
        tracker=mock_tracker,
    )


def _make_bracket(product_id="CL-28MAR26-CDE", side="LONG", status="monitoring",
                  entry_price=68.0, current_price=68.0):
    """Helper to create a RatchetBracket with sensible defaults."""
    return RatchetBracket(
        product_id=product_id,
        side=side,
        entry_price=entry_price,
        quantity=1,
        status=status,
        tick_size=0.01,
        tick_value=1.0,
        current_price=current_price,
        max_favorable_price=entry_price,
        max_adverse_price=entry_price,
    )


# ---------------------------------------------------------------------------
# Lifecycle tests
# ---------------------------------------------------------------------------

class TestLifecycle:
    """Tests for start/stop/run_until_shutdown lifecycle."""

    @pytest.mark.asyncio
    async def test_start_runs_initial_detection(
        self, event_loop_instance, mock_detector, mock_feed
    ):
        """start() calls detect_positions, subscribes new brackets, starts feed."""
        bracket = _make_bracket()
        mock_detector.detect_positions = AsyncMock(return_value=[bracket])

        await event_loop_instance.start()

        mock_detector.detect_positions.assert_called_once()
        mock_feed.subscribe.assert_any_call({bracket.product_id})
        mock_feed.start.assert_called_once()

        await event_loop_instance.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_all_tasks(
        self, event_loop_instance, mock_feed, mock_ratchet
    ):
        """stop() cancels background tasks and stops feed and ratchet manager."""
        await event_loop_instance.start()

        # Verify background tasks were created
        assert len(event_loop_instance._tasks) == 2
        tasks_before = list(event_loop_instance._tasks)

        await event_loop_instance.stop()

        # All tasks should be done after stop
        for task in tasks_before:
            assert task.done()
        assert len(event_loop_instance._tasks) == 0
        mock_feed.stop.assert_called_once()
        mock_ratchet.shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_until_shutdown(self, event_loop_instance):
        """run_until_shutdown starts, then request_shutdown causes it to return."""
        async def shutdown_after_delay():
            await asyncio.sleep(0.1)
            event_loop_instance.request_shutdown()

        task = asyncio.create_task(shutdown_after_delay())
        await event_loop_instance.run_until_shutdown()

        assert not event_loop_instance._running
        await task


# ---------------------------------------------------------------------------
# Price callback tests
# ---------------------------------------------------------------------------

class TestPriceCallback:
    """Tests for the _on_prices callback."""

    def test_on_prices_updates_bracket_and_persists(
        self, event_loop_instance, mock_tracker, mock_ratchet
    ):
        """Callback updates bracket.current_price and calls tracker.persist()."""
        bracket = _make_bracket()
        mock_tracker.get_position = MagicMock(return_value=bracket)

        updates = {
            "CL-28MAR26-CDE": FuturesPriceUpdate(
                product_id="CL-28MAR26-CDE",
                price=68.50,
                timestamp=datetime.now(),
            )
        }
        event_loop_instance._on_prices(updates)

        assert bracket.current_price == 68.50
        mock_tracker.persist.assert_called_once()

    def test_on_prices_evaluates_ratchet(
        self, event_loop_instance, mock_tracker, mock_ratchet
    ):
        """ratchet_manager.evaluate() is called for each updated bracket."""
        bracket = _make_bracket()
        mock_tracker.get_position = MagicMock(return_value=bracket)

        updates = {
            "CL-28MAR26-CDE": FuturesPriceUpdate(
                product_id="CL-28MAR26-CDE",
                price=68.50,
                timestamp=datetime.now(),
            )
        }
        event_loop_instance._on_prices(updates)

        mock_ratchet.evaluate.assert_called_once_with(bracket)

    def test_on_prices_skips_closed_bracket(
        self, event_loop_instance, mock_tracker, mock_ratchet
    ):
        """Bracket with status='closed' is not updated or evaluated."""
        closed_bracket = _make_bracket(status="closed")
        mock_tracker.get_position = MagicMock(return_value=closed_bracket)

        updates = {
            "CL-28MAR26-CDE": FuturesPriceUpdate(
                product_id="CL-28MAR26-CDE",
                price=69.00,
                timestamp=datetime.now(),
            )
        }
        event_loop_instance._on_prices(updates)

        # Closed bracket should not be evaluated
        mock_ratchet.evaluate.assert_not_called()
        # No changes => persist should not be called
        mock_tracker.persist.assert_not_called()


# ---------------------------------------------------------------------------
# Position scan tests
# ---------------------------------------------------------------------------

class TestPositionScan:
    """Tests for position scan and cleanup logic."""

    @pytest.mark.asyncio
    async def test_position_scan_adopts_new(
        self, event_loop_instance, mock_detector, mock_feed
    ):
        """New brackets from detect_positions get subscribed to price feed."""
        new_bracket = _make_bracket(product_id="GC-28MAR26-CDE")

        # First call returns empty (start), second call returns new bracket
        mock_detector.detect_positions = AsyncMock(
            side_effect=[[], [new_bracket]]
        )

        # Use short poll interval to trigger a scan quickly
        event_loop_instance._config = event_loop_instance._config.model_copy(
            update={"position_poll_interval": 0.1, "order_check_interval": 60.0}
        )

        await event_loop_instance.start()
        # Wait long enough for one scan cycle
        await asyncio.sleep(0.3)
        await event_loop_instance.stop()

        # The new bracket should have been subscribed
        mock_feed.subscribe.assert_any_call({new_bracket.product_id})

    def test_drain_closed_subscriptions(
        self, event_loop_instance, mock_detector, mock_feed
    ):
        """Closed positions get unsubscribed from price feed via drain."""
        mock_detector.drain_closed_ids = MagicMock(
            return_value={"CL-CLOSED"}
        )

        event_loop_instance._drain_closed_subscriptions()

        mock_detector.drain_closed_ids.assert_called_once()
        mock_feed.unsubscribe.assert_called_once_with({"CL-CLOSED"})

    def test_drain_closed_subscriptions_empty(
        self, event_loop_instance, mock_detector, mock_feed
    ):
        """No-op when no positions have been closed."""
        mock_detector.drain_closed_ids = MagicMock(return_value=set())

        event_loop_instance._drain_closed_subscriptions()

        mock_feed.unsubscribe.assert_not_called()


# ---------------------------------------------------------------------------
# Order health tests
# ---------------------------------------------------------------------------

class TestOrderHealth:
    """Tests for order health checking and crash recovery."""

    @pytest.mark.asyncio
    async def test_order_health_loop_calls_detector(
        self, event_loop_instance, mock_detector
    ):
        """check_order_health gets called periodically via the health loop."""
        event_loop_instance._config = event_loop_instance._config.model_copy(
            update={"order_check_interval": 0.1, "position_poll_interval": 60.0}
        )

        await event_loop_instance.start()
        # Wait for at least one health check cycle
        await asyncio.sleep(0.3)
        await event_loop_instance.stop()

        mock_detector.check_order_health.assert_called()

    @pytest.mark.asyncio
    async def test_crash_recovery_subscribes_existing(
        self, event_loop_instance, mock_tracker, mock_feed
    ):
        """Positions already in tracker at start get subscribed to price feed."""
        existing = _make_bracket(product_id="SI-28MAR26-CDE")
        mock_tracker.get_active_positions = MagicMock(return_value=[existing])

        await event_loop_instance.start()

        # Should subscribe the existing position from tracker
        mock_feed.subscribe.assert_any_call({existing.product_id})

        await event_loop_instance.stop()
