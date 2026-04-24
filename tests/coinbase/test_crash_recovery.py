"""Tests for crash recovery and robustness scenarios.

Covers:
  - State file recovery (load, corrupt, missing, round-trip preservation)
  - Event loop crash recovery (subscribe recovered positions, health status)
  - Position detector offline close detection and SL re-creation
  - RatchetManager safety when cancel/place orders fail
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.event_loop import CoinbaseEventLoop
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.price_feed import CoinbasePriceFeed
from guardian.coinbase.ratchet_manager import RatchetManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def state_file(tmp_path):
    return tmp_path / "test_state.json"


@pytest.fixture
def sample_state_data():
    """A bracket dict ready to be written to state file."""
    return {
        "CL-28MAR26-CDE": {
            "product_id": "CL-28MAR26-CDE",
            "side": "LONG",
            "entry_price": 68.0,
            "quantity": 1,
            "tp_order_id": "tp-001",
            "tp_price": 69.5,
            "sl_order_id": "sl-001",
            "sl_price": 67.2,
            "status": "monitoring",
            "ratchet_count": 3,
            "max_favorable_price": 68.8,
            "max_adverse_price": 67.5,
            "current_price": 68.5,
            "last_price_update": None,
            "breakeven_hit": True,
            "ratchet_step": 50.0,
            "sl_trail_ratio": 0.6,
            "breakeven_threshold": 50.0,
            "breakeven_buffer": 5.0,
            "extend_tp": True,
            "tp_extension_ratio": 0.5,
            "max_ratchets": 10,
            "tick_size": 0.01,
            "tick_value": 1.0,
            "instrument_name": "Micro Crude Oil",
            "broker_sl_price": 68.05,
            "current_bid": None,
            "current_ask": None,
            "sl_slippage_ticks": 100,
            "created_at": "2026-03-25T10:00:00",
            "closed_at": None,
            "close_reason": None,
            "realized_pnl": None,
        }
    }


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.list_positions = AsyncMock(return_value=[])
    client.get_position = AsyncMock(return_value=None)
    client.list_open_orders = AsyncMock(return_value=[])
    client.cancel_order = AsyncMock(return_value=True)
    client.create_stop_limit_order = AsyncMock(return_value="new-sl-001")
    client.create_limit_order = AsyncMock(return_value="new-tp-001")
    client.get_order = AsyncMock(return_value=None)
    return client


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
    ratchet = MagicMock(spec=RatchetManager)
    ratchet.evaluate = MagicMock()
    ratchet.shutdown = AsyncMock()
    return ratchet


@pytest.fixture
def mock_detector():
    detector = MagicMock(spec=PositionDetector)
    detector.detect_positions = AsyncMock(return_value=[])
    detector.check_order_health = AsyncMock()
    return detector


@pytest.fixture
def mock_health():
    health = MagicMock()
    health.update = MagicMock()
    health.heartbeat = MagicMock()
    return health


@pytest.fixture
def event_loop_instance(
    coinbase_config,
    mock_feed,
    mock_ratchet,
    mock_detector,
    tmp_path,
):
    """CoinbaseEventLoop wired with mocks and a real tracker (empty state)."""
    tracker = CoinbasePositionTracker(tmp_path / "el_state.json")
    loop = CoinbaseEventLoop(
        config=coinbase_config,
        price_feed=mock_feed,
        ratchet_manager=mock_ratchet,
        position_detector=mock_detector,
        tracker=tracker,
        health_check=None,
    )
    return loop


# ===========================================================================
# State file recovery (4 tests)
# ===========================================================================


class TestStateFileRecovery:
    """CoinbasePositionTracker state persistence and crash recovery."""

    def test_tracker_loads_state_on_init(self, state_file, sample_state_data):
        """Save a bracket via one tracker, create a new tracker from the same
        file, and verify the bracket is loaded."""
        # Write state to disk via the first tracker
        tracker1 = CoinbasePositionTracker(state_file)
        bracket = RatchetBracket.from_dict(sample_state_data["CL-28MAR26-CDE"])
        tracker1.add_position(bracket)

        # Second tracker should load the bracket on construction
        tracker2 = CoinbasePositionTracker(state_file)
        loaded = tracker2.get_position("CL-28MAR26-CDE")

        assert loaded is not None
        assert loaded.product_id == "CL-28MAR26-CDE"
        assert loaded.side == "LONG"
        assert loaded.entry_price == 68.0
        assert loaded.status == "monitoring"

    def test_tracker_survives_corrupt_state(self, state_file):
        """Write garbage to the state file; new tracker should start empty
        without raising."""
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text("NOT VALID JSON {{{")

        tracker = CoinbasePositionTracker(state_file)

        assert tracker.get_all_positions() == {}

    def test_tracker_survives_missing_state(self, tmp_path):
        """No state file on disk; tracker starts empty."""
        missing = tmp_path / "nonexistent" / "state.json"

        tracker = CoinbasePositionTracker(missing)

        assert tracker.get_all_positions() == {}
        assert tracker.get_active_positions() == []

    def test_ratchet_count_preserved_across_restart(self, state_file, sample_state_data):
        """A bracket with ratchet_count=3 must survive a save/load round-trip."""
        tracker1 = CoinbasePositionTracker(state_file)
        bracket = RatchetBracket.from_dict(sample_state_data["CL-28MAR26-CDE"])
        assert bracket.ratchet_count == 3
        tracker1.add_position(bracket)

        tracker2 = CoinbasePositionTracker(state_file)
        loaded = tracker2.get_position("CL-28MAR26-CDE")

        assert loaded is not None
        assert loaded.ratchet_count == 3
        assert loaded.breakeven_hit is True
        assert loaded.max_favorable_price == 68.8
        assert loaded.max_adverse_price == 67.5


# ===========================================================================
# Event loop crash recovery (4 tests)
# ===========================================================================


class TestEventLoopCrashRecovery:
    """CoinbaseEventLoop startup and shutdown robustness."""

    @pytest.mark.asyncio
    async def test_event_loop_subscribes_recovered_positions(
        self,
        coinbase_config,
        mock_feed,
        mock_ratchet,
        mock_detector,
        sample_bracket,
        tmp_path,
    ):
        """When the tracker already has positions from a state file, start()
        must subscribe them to the price feed."""
        # Pre-populate the tracker
        tracker = CoinbasePositionTracker(tmp_path / "recovery_state.json")
        tracker.add_position(sample_bracket)

        loop = CoinbaseEventLoop(
            config=coinbase_config,
            price_feed=mock_feed,
            ratchet_manager=mock_ratchet,
            position_detector=mock_detector,
            tracker=tracker,
        )

        await loop.start()
        try:
            # subscribe is called once for initial detection (returns []) and
            # once for each recovered position
            subscribe_calls = mock_feed.subscribe.call_args_list
            subscribed_ids = set()
            for call in subscribe_calls:
                subscribed_ids |= call[0][0]  # positional arg is a set

            assert "CL-28MAR26-CDE" in subscribed_ids
        finally:
            await loop.stop()

    @pytest.mark.asyncio
    async def test_event_loop_health_check_updates_on_start(
        self,
        coinbase_config,
        mock_feed,
        mock_ratchet,
        mock_detector,
        mock_health,
        tmp_path,
    ):
        """Health check should receive status='running' when the loop starts."""
        tracker = CoinbasePositionTracker(tmp_path / "hc_start.json")
        loop = CoinbaseEventLoop(
            config=coinbase_config,
            price_feed=mock_feed,
            ratchet_manager=mock_ratchet,
            position_detector=mock_detector,
            tracker=tracker,
            health_check=mock_health,
        )

        await loop.start()
        try:
            mock_health.update.assert_called_once()
            call_kwargs = mock_health.update.call_args
            assert (
                call_kwargs[1]["status"] == "running" or call_kwargs.kwargs["status"] == "running"
            )
        finally:
            await loop.stop()

    @pytest.mark.asyncio
    async def test_event_loop_health_check_updates_on_stop(
        self,
        coinbase_config,
        mock_feed,
        mock_ratchet,
        mock_detector,
        mock_health,
        tmp_path,
    ):
        """Health check should receive status='stopped' when the loop stops."""
        tracker = CoinbasePositionTracker(tmp_path / "hc_stop.json")
        loop = CoinbaseEventLoop(
            config=coinbase_config,
            price_feed=mock_feed,
            ratchet_manager=mock_ratchet,
            position_detector=mock_detector,
            tracker=tracker,
            health_check=mock_health,
        )

        await loop.start()
        await loop.stop()

        # Last update call should set status="stopped"
        last_call = mock_health.update.call_args_list[-1]
        assert last_call.kwargs.get("status") == "stopped" or (
            last_call[1] and last_call[1].get("status") == "stopped"
        )

    @pytest.mark.asyncio
    async def test_heartbeat_loop_writes_periodically(
        self,
        coinbase_config,
        mock_feed,
        mock_ratchet,
        mock_detector,
        mock_health,
        tmp_path,
    ):
        """Heartbeat loop should call health.heartbeat() after the interval."""
        tracker = CoinbasePositionTracker(tmp_path / "hb_state.json")
        loop = CoinbaseEventLoop(
            config=coinbase_config,
            price_feed=mock_feed,
            ratchet_manager=mock_ratchet,
            position_detector=mock_detector,
            tracker=tracker,
            health_check=mock_health,
        )
        loop._health = mock_health
        loop._running = True
        loop._shutdown_event.clear()

        # Run heartbeat with very short interval, then signal stop
        task = asyncio.create_task(loop._heartbeat_loop(interval=0.05))
        await asyncio.sleep(0.15)
        loop._shutdown_event.set()
        await task

        assert mock_health.heartbeat.call_count >= 1


# ===========================================================================
# Position detector recovery (2 tests)
# ===========================================================================


class TestPositionDetectorRecovery:
    """PositionDetector offline close detection and order health checks."""

    @pytest.mark.asyncio
    async def test_detector_journals_offline_close(
        self,
        mock_client,
        coinbase_config,
        sample_bracket,
        tmp_path,
    ):
        """If a position is tracked locally but absent from the broker, the
        detector should create a CompletedFuturesTrade for it."""
        tracker = CoinbasePositionTracker(tmp_path / "offline_state.json")
        tracker.add_position(sample_bracket)

        # Broker returns no positions -- the tracked position was closed offline
        mock_client.list_positions = AsyncMock(return_value=[])

        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            dry_run=True,
        )

        await detector.detect_positions()

        # The bracket should have been removed and journaled
        assert tracker.get_position("CL-28MAR26-CDE") is None
        assert len(detector.completed_trades) == 1

        trade = detector.completed_trades[0]
        assert trade.product_id == "CL-28MAR26-CDE"
        assert trade.close_reason == "closed_while_offline"

    @pytest.mark.asyncio
    async def test_detector_recreates_missing_sl_on_health_check(
        self,
        mock_client,
        coinbase_config,
        sample_bracket,
        tmp_path,
    ):
        """If the SL order is gone but the position is still on the broker,
        the detector should place a new SL order."""
        tracker = CoinbasePositionTracker(tmp_path / "sl_missing.json")
        sample_bracket.sl_order_id = "old-sl-gone"
        sample_bracket.tp_order_id = "tp-still-open"
        tracker.add_position(sample_bracket)

        # Position still exists on broker
        mock_client.get_position = AsyncMock(
            return_value={
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "number_of_contracts": "1",
                "avg_entry_price": "68.00",
            }
        )

        # SL order is gone (not open), TP order is still open
        async def fake_get_order(order_id):
            if order_id == "tp-still-open":
                return {"order_id": "tp-still-open", "status": "OPEN"}
            # SL order is missing
            return None

        mock_client.get_order = AsyncMock(side_effect=fake_get_order)
        mock_client.create_stop_limit_order = AsyncMock(return_value="new-sl-002")

        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            dry_run=False,
        )

        await detector.check_order_health()

        # A new SL order should have been placed
        mock_client.create_stop_limit_order.assert_called_once()
        refreshed = tracker.get_position("CL-28MAR26-CDE")
        assert refreshed is not None
        assert refreshed.sl_order_id == "new-sl-002"


# ===========================================================================
# RatchetManager safety (2 tests)
# ===========================================================================


class TestRatchetManagerSafety:
    """RatchetManager order failure handling."""

    def test_ratchet_step_1_is_memory_only(
        self,
        mock_client,
        sample_bracket,
        tmp_path,
    ):
        """Ratchet step 1 updates soft stop in memory only (no broker trail).

        Broker stop trails starting at step 2+. Step 1 keeps the broker
        stop at breakeven and only updates sl_price and ratchet_count.
        """
        tracker = CoinbasePositionTracker(tmp_path / "ratchet_memory.json")
        sample_bracket.sl_order_id = "sl-original"
        sample_bracket.sl_price = 68.05
        sample_bracket.broker_sl_price = 68.05  # at breakeven
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 0
        # 60 ticks MFE -> 1 ratchet step
        sample_bracket.current_price = 68.60
        sample_bracket.max_favorable_price = 68.60
        tracker.add_position(sample_bracket)

        manager = RatchetManager(
            client=mock_client,
            tracker=tracker,
            dry_run=False,
        )

        manager.evaluate(sample_bracket)

        # step 1: sl = 68.00 + (1*50*0.6*0.01) = 68.30
        assert sample_bracket.sl_price == pytest.approx(68.30)
        assert sample_bracket.ratchet_count == 1
        # Broker order ID unchanged (no trail at step 1)
        assert sample_bracket.sl_order_id == "sl-original"
        assert sample_bracket.broker_sl_price == pytest.approx(68.05)
        # No broker API calls made
        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()

    def test_ratchet_persists_state_after_memory_update(
        self,
        mock_client,
        sample_bracket,
        tmp_path,
    ):
        """Ratchet step updates bracket in memory; event loop persist writes
        it to disk. This test mimics the event loop calling persist after
        evaluate() returns."""
        tracker = CoinbasePositionTracker(tmp_path / "ratchet_persist.json")
        sample_bracket.sl_order_id = "sl-original"
        sample_bracket.sl_price = 68.05
        sample_bracket.broker_sl_price = 68.05
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 0
        # 60 ticks MFE -> 1 ratchet step
        sample_bracket.current_price = 68.60
        sample_bracket.max_favorable_price = 68.60
        tracker.add_position(sample_bracket)

        manager = RatchetManager(
            client=mock_client,
            tracker=tracker,
            dry_run=False,
        )

        manager.evaluate(sample_bracket)
        # Event loop persists after evaluate() returns
        tracker.persist()

        # State should be persisted to disk
        state_file = tmp_path / "ratchet_persist.json"
        assert state_file.exists()
        with open(state_file) as f:
            data = json.load(f)
        saved = data[sample_bracket.product_id]
        # step 1: 68.00 + (1*50*0.6*0.01) = 68.30
        assert saved["sl_price"] == pytest.approx(68.30)
        assert saved["ratchet_count"] == 1


# ===========================================================================
# broker_sl_price state compatibility (3 tests)
# ===========================================================================


class TestBrokerSlPriceStateCompat:
    """Forward and backward compatibility for broker_sl_price in state files."""

    def test_state_with_broker_sl_price_roundtrips(self, state_file, sample_state_data):
        """State file WITH broker_sl_price loads and preserves the value."""
        tracker1 = CoinbasePositionTracker(state_file)
        bracket = RatchetBracket.from_dict(sample_state_data["CL-28MAR26-CDE"])
        tracker1.add_position(bracket)

        tracker2 = CoinbasePositionTracker(state_file)
        loaded = tracker2.get_position("CL-28MAR26-CDE")

        assert loaded is not None
        assert loaded.broker_sl_price == 68.05

    def test_state_without_broker_sl_price_defaults_to_none(self, state_file):
        """State file from before GUARDIAN-19 (no broker_sl_price) loads
        correctly with broker_sl_price defaulting to None."""
        old_state = {
            "CL-28MAR26-CDE": {
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "entry_price": 68.0,
                "quantity": 1,
                "tp_order_id": None,
                "tp_price": 69.5,
                "sl_order_id": None,
                "sl_price": 67.2,
                "status": "monitoring",
                "ratchet_count": 0,
                "breakeven_hit": False,
                "ratchet_step": 50.0,
                "sl_trail_ratio": 0.6,
                "breakeven_threshold": 50.0,
                "breakeven_buffer": 5.0,
                "extend_tp": True,
                "tp_extension_ratio": 0.5,
                "max_ratchets": 10,
                "tick_size": 0.01,
                "tick_value": 1.0,
                "instrument_name": "Micro Crude Oil",
                "max_favorable_price": None,
                "max_adverse_price": None,
                "current_price": None,
                "last_price_update": None,
                "created_at": "2026-03-25T10:00:00",
                "closed_at": None,
                "close_reason": None,
                "realized_pnl": None,
                # broker_sl_price intentionally ABSENT (pre-GUARDIAN-19 state)
            }
        }
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(old_state))

        tracker = CoinbasePositionTracker(state_file)
        loaded = tracker.get_position("CL-28MAR26-CDE")

        assert loaded is not None
        assert loaded.broker_sl_price is None

    def test_broker_sl_price_persisted_after_breakeven(
        self,
        mock_client,
        sample_bracket,
        tmp_path,
    ):
        """Phase 3: after breakeven, broker_sl_price stays at the disaster
        level set at adoption and survives a tracker reload (breakeven only
        moves the in-memory soft stop; the broker stop never moves)."""
        tracker = CoinbasePositionTracker(tmp_path / "be_persist.json")
        sample_bracket.sl_order_id = "disaster-sl"
        sample_bracket.sl_price = 67.20
        sample_bracket.broker_sl_price = 66.80  # disaster level
        sample_bracket.breakeven_hit = False
        tracker.add_position(sample_bracket)

        # Simulate breakeven: only sl_price (soft stop) moves.
        sample_bracket.sl_price = 68.05
        sample_bracket.breakeven_hit = True
        # sl_order_id + broker_sl_price unchanged
        tracker.persist()

        # Reload from disk
        tracker2 = CoinbasePositionTracker(tmp_path / "be_persist.json")
        loaded = tracker2.get_position(sample_bracket.product_id)

        assert loaded is not None
        # Broker disaster stop unchanged through breakeven
        assert loaded.broker_sl_price == pytest.approx(66.80)
        assert loaded.sl_order_id == "disaster-sl"
        assert loaded.sl_price == pytest.approx(68.05)
        assert loaded.breakeven_hit is True

    def test_state_without_disaster_stop_multiplier_defaults_to_one_point_five(self, state_file):
        """Phase 3: old state files (before GUARDIAN-32) load cleanly with
        disaster_stop_multiplier defaulting to 1.5."""
        old_state = {
            "CL-28MAR26-CDE": {
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "entry_price": 68.0,
                "quantity": 1,
                "tp_order_id": None,
                "tp_price": 69.5,
                "sl_order_id": None,
                "sl_price": 67.2,
                "broker_sl_price": 67.2,  # pre-Phase-3 broker stop at soft level
                "status": "monitoring",
                "ratchet_count": 0,
                "breakeven_hit": False,
                "ratchet_step": 50.0,
                "sl_trail_ratio": 0.6,
                "breakeven_threshold": 50.0,
                "breakeven_buffer": 5.0,
                "max_ratchets": 10,
                "sl_slippage_ticks": 100,
                "tick_size": 0.01,
                "tick_value": 1.0,
                "instrument_name": "Micro Crude Oil",
                "max_favorable_price": None,
                "max_adverse_price": None,
                "current_price": None,
                "last_price_update": None,
                "created_at": "2026-03-25T10:00:00",
                "closed_at": None,
                "close_reason": None,
                "realized_pnl": None,
                # disaster_stop_multiplier intentionally ABSENT (pre-Phase 3)
            }
        }
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(old_state))

        tracker = CoinbasePositionTracker(state_file)
        loaded = tracker.get_position("CL-28MAR26-CDE")

        assert loaded is not None
        assert loaded.disaster_stop_multiplier == 1.5
