"""Tests for CoinbasePositionTracker atomic persistence."""

import json
import pytest
from pathlib import Path

from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.position_tracker import CoinbasePositionTracker


@pytest.fixture
def tracker(tmp_path) -> CoinbasePositionTracker:
    """Fresh tracker with temp state file."""
    return CoinbasePositionTracker(tmp_path / "state.json")


class TestAddRemove:
    """Basic position tracking."""

    def test_add_position(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        assert tracker.get_position("CL-28MAR26-CDE") is sample_bracket

    def test_remove_position(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        removed = tracker.remove_position("CL-28MAR26-CDE")
        assert removed is sample_bracket
        assert tracker.get_position("CL-28MAR26-CDE") is None

    def test_remove_nonexistent(self, tracker):
        assert tracker.remove_position("NONEXISTENT") is None

    def test_get_active_positions(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        active = tracker.get_active_positions()
        assert len(active) == 1

    def test_get_active_excludes_closed(self, tracker, sample_bracket):
        sample_bracket.status = "closed"
        tracker.add_position(sample_bracket)
        active = tracker.get_active_positions()
        assert len(active) == 0

    def test_get_all_positions(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        all_pos = tracker.get_all_positions()
        assert "CL-28MAR26-CDE" in all_pos


class TestPersistence:
    """Atomic write and crash recovery."""

    def test_state_file_created_on_add(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        assert tracker.state_file.exists()

    def test_state_file_is_valid_json(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        data = json.loads(tracker.state_file.read_text())
        assert "CL-28MAR26-CDE" in data

    def test_round_trip_recovery(self, tmp_path, sample_bracket):
        state_file = tmp_path / "state.json"
        tracker1 = CoinbasePositionTracker(state_file)
        tracker1.add_position(sample_bracket)

        # Create a new tracker from the same state file
        tracker2 = CoinbasePositionTracker(state_file)
        recovered = tracker2.get_position("CL-28MAR26-CDE")
        assert recovered is not None
        assert recovered.product_id == "CL-28MAR26-CDE"
        assert recovered.side == "LONG"
        assert recovered.entry_price == 68.00
        assert recovered.ratchet_step == 50

    def test_persist_updates_file(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        sample_bracket.current_price = 69.00
        sample_bracket.ratchet_count = 2
        tracker.persist()

        # Reload and verify
        tracker2 = CoinbasePositionTracker(tracker.state_file)
        b = tracker2.get_position("CL-28MAR26-CDE")
        assert b.current_price == 69.00
        assert b.ratchet_count == 2

    def test_remove_updates_file(self, tmp_path, sample_bracket):
        state_file = tmp_path / "state.json"
        tracker1 = CoinbasePositionTracker(state_file)
        tracker1.add_position(sample_bracket)
        tracker1.remove_position("CL-28MAR26-CDE")

        tracker2 = CoinbasePositionTracker(state_file)
        assert tracker2.get_position("CL-28MAR26-CDE") is None


class TestCrashRecovery:
    """Edge cases for state file loading."""

    def test_missing_state_file(self, tmp_path):
        tracker = CoinbasePositionTracker(tmp_path / "nonexistent.json")
        assert tracker.get_active_positions() == []

    def test_corrupt_json(self, tmp_path):
        state_file = tmp_path / "state.json"
        state_file.write_text("{invalid json")
        tracker = CoinbasePositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_unexpected_format(self, tmp_path):
        state_file = tmp_path / "state.json"
        state_file.write_text('"just a string"')
        tracker = CoinbasePositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_partial_bracket_data_skipped(self, tmp_path):
        state_file = tmp_path / "state.json"
        state_file.write_text(json.dumps({
            "GOOD": {
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "entry_price": 68.0,
                "quantity": 1,
            },
            "BAD": {"incomplete": True},
        }))
        tracker = CoinbasePositionTracker(state_file)
        assert tracker.get_position("GOOD") is not None
        assert tracker.get_position("BAD") is None

    def test_tmp_file_cleaned_up(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        tmp_path = tracker.state_file.with_suffix(".tmp")
        assert not tmp_path.exists()

    def test_state_file_parent_created(self, tmp_path, sample_bracket):
        deep_path = tmp_path / "deep" / "nested" / "state.json"
        tracker = CoinbasePositionTracker(deep_path)
        tracker.add_position(sample_bracket)
        assert deep_path.exists()
