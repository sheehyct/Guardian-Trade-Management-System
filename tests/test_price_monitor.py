"""Tests for PriceMonitor — orchestrates MFE/MAE tracking."""

from datetime import datetime

import pytest
from unittest.mock import AsyncMock, MagicMock, call

from guardian.exit_manager import ExitBracket
from guardian.price_monitor import PriceMonitor
from guardian.price_source import PriceUpdate


class FakePriceSource:
    """Test double that satisfies PriceSource protocol."""

    def __init__(self):
        self.callback = None
        self.subscribed: set[str] = set()
        self.unsubscribed: set[str] = set()
        self.started = False
        self.stopped = False

    def set_callback(self, callback):
        self.callback = callback

    def subscribe(self, symbols):
        self.subscribed |= symbols

    def unsubscribe(self, symbols):
        self.unsubscribed |= symbols

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True

    def fire(self, updates):
        """Simulate price update delivery."""
        if self.callback:
            self.callback(updates)


@pytest.fixture
def fake_source():
    return FakePriceSource()


@pytest.fixture
def mock_tracker():
    tracker = MagicMock()
    tracker.persist = MagicMock()
    return tracker


@pytest.fixture
def sample_bracket():
    return ExitBracket(
        position_symbol="SPY260301C00610000",
        entry_price=5.00,
        entry_quantity=1,
        profit_target_price=6.00,
        stop_loss_price=4.50,
        status="active",
    )


@pytest.fixture
def monitor(fake_source, mock_tracker):
    return PriceMonitor(fake_source, mock_tracker)


class TestTrackPosition:
    def test_track_subscribes_to_source(self, monitor, fake_source, sample_bracket):
        monitor.track_position(sample_bracket)
        assert "SPY260301C00610000" in fake_source.subscribed

    def test_track_initializes_mfe_mae_to_entry(self, monitor, sample_bracket):
        monitor.track_position(sample_bracket)
        assert sample_bracket.mfe_price == 5.00
        assert sample_bracket.mae_price == 5.00
        assert sample_bracket.mfe_pct == 0.0
        assert sample_bracket.mae_pct == 0.0

    def test_track_preserves_existing_mfe_mae(self, monitor):
        """If bracket already has MFE/MAE (e.g., from state reload), don't overwrite."""
        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            mfe_price=6.50,
            mae_price=4.20,
            mfe_pct=0.30,
            mae_pct=-0.16,
        )
        monitor.track_position(bracket)
        assert bracket.mfe_price == 6.50
        assert bracket.mae_price == 4.20

    def test_track_stores_bracket(self, monitor, sample_bracket):
        monitor.track_position(sample_bracket)
        assert "SPY260301C00610000" in monitor._brackets


class TestUntrackPosition:
    def test_untrack_unsubscribes_from_source(self, monitor, fake_source, sample_bracket):
        monitor.track_position(sample_bracket)
        monitor.untrack_position("SPY260301C00610000")
        assert "SPY260301C00610000" in fake_source.unsubscribed

    def test_untrack_removes_bracket(self, monitor, sample_bracket):
        monitor.track_position(sample_bracket)
        monitor.untrack_position("SPY260301C00610000")
        assert "SPY260301C00610000" not in monitor._brackets

    def test_untrack_nonexistent_no_error(self, monitor):
        monitor.untrack_position("NONEXISTENT")


class TestMFEMAEUpdates:
    def test_price_above_entry_updates_mfe(self, monitor, fake_source, mock_tracker, sample_bracket):
        monitor.track_position(sample_bracket)
        now = datetime(2026, 3, 1, 14, 30)

        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.50, timestamp=now,
            )
        })

        assert sample_bracket.mfe_price == 5.50
        assert sample_bracket.mfe_pct == 0.10  # (5.50 - 5.00) / 5.00
        assert sample_bracket.current_price == 5.50
        assert sample_bracket.last_price_update == now
        mock_tracker.persist.assert_called()

    def test_price_below_entry_updates_mae(self, monitor, fake_source, mock_tracker, sample_bracket):
        monitor.track_position(sample_bracket)
        now = datetime(2026, 3, 1, 14, 30)

        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=4.00, timestamp=now,
            )
        })

        assert sample_bracket.mae_price == 4.00
        assert sample_bracket.mae_pct == -0.20  # (4.00 - 5.00) / 5.00
        mock_tracker.persist.assert_called()

    def test_mfe_only_increases(self, monitor, fake_source, sample_bracket):
        """MFE should never decrease."""
        monitor.track_position(sample_bracket)

        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=6.00,
            )
        })
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.50,
            )
        })

        assert sample_bracket.mfe_price == 6.00  # stays at high
        assert sample_bracket.current_price == 5.50  # current updated

    def test_mae_only_decreases(self, monitor, fake_source, sample_bracket):
        """MAE should never increase."""
        monitor.track_position(sample_bracket)

        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=4.00,
            )
        })
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=4.50,
            )
        })

        assert sample_bracket.mae_price == 4.00  # stays at low

    def test_both_mfe_and_mae_tracked_across_moves(self, monitor, fake_source, sample_bracket):
        """Full price journey: up, down, up — MFE/MAE capture extremes."""
        monitor.track_position(sample_bracket)

        # Price goes up
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=7.00,
            )
        })
        # Price drops
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=3.00,
            )
        })
        # Price recovers
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.50,
            )
        })

        assert sample_bracket.mfe_price == 7.00
        assert sample_bracket.mfe_pct == 0.40   # (7-5)/5
        assert sample_bracket.mae_price == 3.00
        assert sample_bracket.mae_pct == -0.40  # (3-5)/5
        assert sample_bracket.current_price == 5.50

    def test_untracked_symbol_ignored(self, monitor, fake_source, mock_tracker):
        """Price updates for untracked symbols don't cause errors."""
        fake_source.fire({
            "UNKNOWN": PriceUpdate(symbol="UNKNOWN", price=100.0)
        })
        mock_tracker.persist.assert_not_called()

    def test_persist_called_on_update(self, monitor, fake_source, mock_tracker, sample_bracket):
        monitor.track_position(sample_bracket)

        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.25,
            )
        })

        mock_tracker.persist.assert_called_once()

    def test_persist_not_called_when_no_tracked_matches(self, monitor, fake_source, mock_tracker):
        """If no tracked symbols match the update, persist is not called."""
        fake_source.fire({
            "UNTRACKED": PriceUpdate(symbol="UNTRACKED", price=100.0)
        })
        mock_tracker.persist.assert_not_called()


class TestMultiplePositions:
    def test_multiple_positions_tracked(self, monitor, fake_source, mock_tracker):
        b1 = ExitBracket(
            position_symbol="SYM1", entry_price=5.00, entry_quantity=1,
            profit_target_price=6.00, stop_loss_price=4.50, status="active",
        )
        b2 = ExitBracket(
            position_symbol="SYM2", entry_price=10.00, entry_quantity=2,
            profit_target_price=12.00, stop_loss_price=9.00, status="active",
        )
        monitor.track_position(b1)
        monitor.track_position(b2)

        fake_source.fire({
            "SYM1": PriceUpdate(symbol="SYM1", price=6.00),
            "SYM2": PriceUpdate(symbol="SYM2", price=8.00),
        })

        assert b1.mfe_price == 6.00
        assert b2.mae_price == 8.00
        assert b2.mae_pct == -0.20  # (8-10)/10


class TestTrailingStopIntegration:
    """Tests for TrailingStopManager integration with PriceMonitor."""

    def test_trailing_manager_called_after_mfe_update(self, fake_source, mock_tracker):
        """After MFE/MAE update, trailing manager.evaluate() should be called."""
        mock_trailing = MagicMock()
        mock_trailing.evaluate = MagicMock()
        monitor = PriceMonitor(fake_source, mock_tracker,
                               trailing_stop_manager=mock_trailing)

        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            status="active",
        )
        monitor.track_position(bracket)

        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.50,
            )
        })

        mock_trailing.evaluate.assert_called_once_with(bracket)

    def test_trailing_manager_not_called_when_no_tracked_update(
        self, fake_source, mock_tracker
    ):
        """Trailing manager should not be called if no tracked symbols updated."""
        mock_trailing = MagicMock()
        mock_trailing.evaluate = MagicMock()
        monitor = PriceMonitor(fake_source, mock_tracker,
                               trailing_stop_manager=mock_trailing)

        fake_source.fire({
            "UNTRACKED": PriceUpdate(symbol="UNTRACKED", price=100.0)
        })

        mock_trailing.evaluate.assert_not_called()

    def test_trailing_manager_exception_does_not_crash_monitor(
        self, fake_source, mock_tracker
    ):
        """Exception in trailing evaluate should be logged, not propagated."""
        mock_trailing = MagicMock()
        mock_trailing.evaluate = MagicMock(side_effect=RuntimeError("boom"))
        monitor = PriceMonitor(fake_source, mock_tracker,
                               trailing_stop_manager=mock_trailing)

        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            status="active",
        )
        monitor.track_position(bracket)

        # Should not raise
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.50,
            )
        })

    def test_no_trailing_manager_still_works(self, fake_source, mock_tracker):
        """PriceMonitor without trailing manager should work as before."""
        monitor = PriceMonitor(fake_source, mock_tracker)  # No trailing_stop_manager

        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            status="active",
        )
        monitor.track_position(bracket)

        # Should not raise
        fake_source.fire({
            "SPY260301C00610000": PriceUpdate(
                symbol="SPY260301C00610000", price=5.50,
            )
        })
        assert bracket.mfe_price == 5.50


class TestStartStop:
    @pytest.mark.asyncio
    async def test_start_starts_source(self, monitor, fake_source):
        await monitor.start()
        assert fake_source.started is True

    @pytest.mark.asyncio
    async def test_stop_stops_source(self, monitor, fake_source):
        await monitor.start()
        await monitor.stop()
        assert fake_source.stopped is True
