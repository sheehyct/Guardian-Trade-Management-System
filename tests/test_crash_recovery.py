"""Crash recovery tests for GUARDIAN.

Validates system behavior when the bot crashes at various points in the
fill -> bracket -> persist pipeline. All tests use local state files only;
no market or API access is needed.
"""

import json
from datetime import datetime

import pytest

from guardian.exit_manager import ExitBracket
from guardian.position_tracker import PositionTracker


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def state_file(tmp_path):
    """Temporary state file path."""
    return tmp_path / "guardian_state.json"


def _make_bracket(
    symbol="SPY260220C00600000",
    entry_price=5.00,
    quantity=1,
    profit_target=6.00,
    stop_loss=4.50,
    profit_order_id=100001,
    stop_order_id=100002,
    profile_key=None,
    status="active",
    created_at=None,
):
    """Helper to build an ExitBracket with sensible defaults."""
    return ExitBracket(
        position_symbol=symbol,
        entry_price=entry_price,
        entry_quantity=quantity,
        profit_target_price=profit_target,
        stop_loss_price=stop_loss,
        profit_order_id=profit_order_id,
        stop_order_id=stop_order_id,
        profile_key=profile_key,
        status=status,
        created_at=created_at or datetime.now(),
    )


def _write_state(state_file, positions_dict):
    """Write a raw dict to the state file as JSON."""
    state_file.write_text(json.dumps(positions_dict, indent=2))


def _raw_position_entry(
    symbol="SPY260220C00600000",
    entry_price=5.00,
    quantity=1,
    profit_target=6.00,
    stop_loss=4.50,
    profit_order_id=100001,
    stop_order_id=100002,
    profile_key=None,
    status="active",
    created_at="2026-02-22T14:30:00",
):
    """Build a raw state-file dict entry matching PositionTracker's format."""
    return {
        "position_symbol": symbol,
        "entry_price": entry_price,
        "entry_quantity": quantity,
        "profit_target_price": profit_target,
        "stop_loss_price": stop_loss,
        "profit_order_id": profit_order_id,
        "stop_order_id": stop_order_id,
        "profile_key": profile_key,
        "status": status,
        "created_at": created_at,
    }


# ---------------------------------------------------------------------------
# Scenario 1: Crash after fill, before OCO submission
# State file has no record of the position. Broker shows it as unmanaged.
# ---------------------------------------------------------------------------

class TestCrashAfterFillBeforeBracket:
    """Simulate crash after a fill executes but before OCO bracket is submitted
    and before the position is persisted to the state file."""

    def test_empty_tracker_detects_all_broker_positions_as_unmanaged(self, state_file):
        """If GUARDIAN crashed before persisting anything, every broker position
        is unmanaged."""
        tracker = PositionTracker(state_file)

        broker_positions = [
            {"symbol": "SPY260220C00600000", "quantity": 1},
            {"symbol": "AAPL260320C00200000", "quantity": 2},
        ]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 2
        symbols = {p["symbol"] for p in unmanaged}
        assert symbols == {"SPY260220C00600000", "AAPL260320C00200000"}

    def test_partial_tracker_detects_new_fill_as_unmanaged(self, state_file):
        """Tracker has one managed position from before the crash.  A second
        position filled right before the crash and was never persisted."""
        tracker = PositionTracker(state_file)
        tracker.add_position(_make_bracket(symbol="QQQ260220C00500000"))

        broker_positions = [
            {"symbol": "QQQ260220C00500000", "quantity": 1},  # managed
            {"symbol": "SPY260220C00600000", "quantity": 1},  # new/unmanaged
        ]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 1
        assert unmanaged[0]["symbol"] == "SPY260220C00600000"


# ---------------------------------------------------------------------------
# Scenario 2: Crash after OCO submission, before state save
# OCO is live at Tradier but state file does not know about the position.
# ---------------------------------------------------------------------------

class TestCrashAfterOCOBeforeStateSave:
    """The OCO bracket was submitted to Tradier but GUARDIAN crashed before
    PositionTracker.add_position() completed the state write."""

    def test_position_with_live_oco_appears_unmanaged(self, state_file):
        """On restart, the position is at the broker but not in the state file.
        get_unmanaged_positions must flag it regardless of the bracket orders
        existing at the exchange."""
        tracker = PositionTracker(state_file)

        broker_positions = [
            {"symbol": "SPY260220C00600000", "quantity": 1},
        ]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 1
        assert unmanaged[0]["symbol"] == "SPY260220C00600000"

    def test_multiple_positions_mixed_managed_state(self, state_file):
        """Two positions at the broker: one was fully persisted, the other
        had its OCO submitted but the state write did not complete."""
        tracker = PositionTracker(state_file)
        tracker.add_position(
            _make_bracket(
                symbol="QQQ260220C00500000",
                profit_order_id=200001,
                stop_order_id=200002,
            )
        )

        broker_positions = [
            {"symbol": "QQQ260220C00500000", "quantity": 1},
            {"symbol": "SPY260220C00600000", "quantity": 1},
        ]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 1
        assert unmanaged[0]["symbol"] == "SPY260220C00600000"


# ---------------------------------------------------------------------------
# Scenario 3: Partial / corrupt state file recovery
# os.replace failed, leaving state_file.tmp but no valid state_file.
# ---------------------------------------------------------------------------

class TestPartialOrCorruptStateFile:
    """Simulate the atomic write failing partway through -- the .tmp file
    exists but the final rename never happened."""

    def test_tmp_file_exists_no_main_file_starts_fresh(self, state_file):
        """If only .tmp exists (os.replace never completed), the tracker
        should start fresh because it only reads the final state_file path."""
        tmp_path = state_file.with_suffix(".tmp")
        _write_state(tmp_path, {
            "SPY260220C00600000": _raw_position_entry(),
        })
        # The main state_file does not exist.
        assert not state_file.exists()

        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []
        assert tracker.get_position("SPY260220C00600000") is None

    def test_corrupt_json_in_state_file_starts_fresh(self, state_file):
        """Truncated or garbled JSON should be handled gracefully."""
        state_file.write_text('{"SPY260220C00600000": {"position_symbol": "SP')

        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_empty_json_object_is_valid(self, state_file):
        """An empty JSON object is valid -- zero positions."""
        state_file.write_text("{}")

        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_binary_garbage_in_state_file(self, state_file):
        """Non-text data in the state file should not crash the tracker."""
        state_file.write_bytes(b"\x00\x01\x02\xff\xfe\xfd")

        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []


# ---------------------------------------------------------------------------
# Scenario 4: State file with stale positions
# Positions in state that no longer exist at the broker.
# ---------------------------------------------------------------------------

class TestStalePositionsInState:
    """Positions that were closed or expired at the broker while GUARDIAN
    was offline. The state file still lists them as active."""

    def test_stale_positions_not_in_broker_list(self, state_file):
        """Positions in state but absent from broker are stale. They should
        NOT appear in the unmanaged list (they are tracked, just outdated)."""
        tracker = PositionTracker(state_file)
        tracker.add_position(_make_bracket(symbol="SPY260220C00600000"))
        tracker.add_position(_make_bracket(symbol="AAPL260320C00200000",
                                           profit_order_id=200001,
                                           stop_order_id=200002))

        # Broker only has one of the two; the other was filled/expired offline
        broker_positions = [
            {"symbol": "SPY260220C00600000", "quantity": 1},
        ]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 0

    def test_stale_positions_detected_by_comparing_against_tracker(self, state_file):
        """Demonstrate the detection pattern: symbols tracked but not at broker
        are stale. The caller can derive this via set difference."""
        tracker = PositionTracker(state_file)
        tracker.add_position(_make_bracket(symbol="SPY260220C00600000"))
        tracker.add_position(_make_bracket(symbol="AAPL260320C00200000",
                                           profit_order_id=200001,
                                           stop_order_id=200002))

        broker_positions = [
            {"symbol": "SPY260220C00600000", "quantity": 1},
        ]

        # Stale = tracked symbols that have no corresponding broker position
        broker_symbols = {p["symbol"] for p in broker_positions}
        tracked_symbols = {b.position_symbol for b in tracker.get_active_positions()}
        stale = tracked_symbols - broker_symbols

        assert stale == {"AAPL260320C00200000"}


# ---------------------------------------------------------------------------
# Scenario 5: Normal restart with valid state
# ---------------------------------------------------------------------------

class TestNormalRestart:
    """Happy path: state file exists with valid data, tracker loads it."""

    def test_loads_all_fields_correctly(self, state_file):
        """All ExitBracket fields including profile_key survive the roundtrip."""
        original = _make_bracket(
            symbol="SPY260220C00600000",
            entry_price=5.00,
            quantity=1,
            profit_target=6.00,
            stop_loss=4.50,
            profit_order_id=100001,
            stop_order_id=100002,
            profile_key="index_etf_call_cheap",
            status="active",
        )

        tracker1 = PositionTracker(state_file)
        tracker1.add_position(original)

        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260220C00600000")

        assert loaded is not None
        assert loaded.position_symbol == "SPY260220C00600000"
        assert loaded.entry_price == 5.00
        assert loaded.entry_quantity == 1
        assert loaded.profit_target_price == 6.00
        assert loaded.stop_loss_price == 4.50
        assert loaded.profit_order_id == 100001
        assert loaded.stop_order_id == 100002
        assert loaded.profile_key == "index_etf_call_cheap"
        assert loaded.status == "active"
        assert isinstance(loaded.created_at, datetime)

    def test_multiple_positions_survive_restart(self, state_file):
        """Multiple positions should all load correctly."""
        tracker1 = PositionTracker(state_file)
        tracker1.add_position(_make_bracket(symbol="SPY260220C00600000"))
        tracker1.add_position(_make_bracket(symbol="QQQ260220C00500000",
                                            profit_order_id=200001,
                                            stop_order_id=200002))
        tracker1.add_position(_make_bracket(symbol="AAPL260320C00200000",
                                            profit_order_id=300001,
                                            stop_order_id=300002,
                                            status="pending"))

        tracker2 = PositionTracker(state_file)
        assert tracker2.get_position("SPY260220C00600000") is not None
        assert tracker2.get_position("QQQ260220C00500000") is not None
        assert tracker2.get_position("AAPL260320C00200000") is not None
        assert len(tracker2.get_active_positions()) == 2  # pending excluded

    def test_pending_bracket_status_preserved(self, state_file):
        """A bracket with status='pending' (OCO not yet confirmed) should
        retain that status on reload."""
        tracker1 = PositionTracker(state_file)
        tracker1.add_position(_make_bracket(
            symbol="SPY260220C00600000",
            profit_order_id=None,
            stop_order_id=None,
            status="pending",
        ))

        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260220C00600000")
        assert loaded is not None
        assert loaded.status == "pending"
        assert loaded.profit_order_id is None
        assert loaded.stop_order_id is None


# ---------------------------------------------------------------------------
# Scenario 6: Empty vs missing state file
# ---------------------------------------------------------------------------

class TestEmptyOrMissingStateFile:
    """Both an empty file and a missing file should result in a clean start."""

    def test_missing_state_file_starts_fresh(self, state_file):
        """No file on disk at all -- fresh tracker."""
        assert not state_file.exists()
        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []
        assert tracker.get_position("anything") is None

    def test_empty_file_starts_fresh(self, state_file):
        """Zero-byte file on disk -- treated as corrupt, starts fresh."""
        state_file.write_text("")
        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_whitespace_only_file_starts_fresh(self, state_file):
        """File with only whitespace -- treated as corrupt JSON."""
        state_file.write_text("   \n\n  ")
        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_tracker_can_write_after_missing_file_start(self, state_file):
        """After starting from no file, adding a position should create
        the state file and survive a reload."""
        tracker1 = PositionTracker(state_file)
        tracker1.add_position(_make_bracket(symbol="SPY260220C00600000"))

        assert state_file.exists()

        tracker2 = PositionTracker(state_file)
        assert tracker2.get_position("SPY260220C00600000") is not None
