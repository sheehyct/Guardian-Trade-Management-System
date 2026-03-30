"""Tests for the PositionTracker module."""

import json
from datetime import date, datetime

import pytest

from guardian.exit_manager import ExitBracket
from guardian.position_tracker import PositionTracker, parse_occ_expiration


@pytest.fixture
def state_file(tmp_path):
    """Temporary state file path."""
    return tmp_path / "guardian_state.json"


@pytest.fixture
def tracker(state_file):
    """Fresh PositionTracker with temp state file."""
    return PositionTracker(state_file)


@pytest.fixture
def sample_bracket():
    """An active ExitBracket for testing."""
    return ExitBracket(
        position_symbol="SPY260220C00600000",
        entry_price=5.00,
        entry_quantity=1,
        profit_target_price=6.00,
        stop_loss_price=4.50,
        profit_order_id=100001,
        stop_order_id=100002,
        status="active",
    )


class TestAddAndGetPosition:
    def test_add_and_get(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        result = tracker.get_position("SPY260220C00600000")

        assert result is not None
        assert result.entry_price == 5.00
        assert result.profit_target_price == 6.00
        assert result.status == "active"

    def test_get_missing_returns_none(self, tracker):
        assert tracker.get_position("NONEXISTENT") is None


class TestRemovePosition:
    def test_remove_existing(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        tracker.remove_position("SPY260220C00600000")

        assert tracker.get_position("SPY260220C00600000") is None

    def test_remove_nonexistent_no_error(self, tracker):
        """Removing a symbol that doesn't exist should not raise."""
        tracker.remove_position("NONEXISTENT")


class TestGetActivePositions:
    def test_filters_by_active_status(self, tracker):
        active = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            status="active",
        )
        pending = ExitBracket(
            position_symbol="AAPL260320C00200000",
            entry_price=10.00,
            entry_quantity=2,
            profit_target_price=12.00,
            stop_loss_price=9.00,
            status="pending",
        )
        completed = ExitBracket(
            position_symbol="TSLA260220P00300000",
            entry_price=8.00,
            entry_quantity=1,
            profit_target_price=9.60,
            stop_loss_price=7.20,
            status="completed",
        )

        tracker.add_position(active)
        tracker.add_position(pending)
        tracker.add_position(completed)

        active_positions = tracker.get_active_positions()
        assert len(active_positions) == 1
        assert active_positions[0].position_symbol == "SPY260220C00600000"


class TestGetUnmanagedPositions:
    def test_detects_unmanaged(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)

        broker_positions = [
            {"symbol": "SPY260220C00600000", "quantity": 1},
            {"symbol": "AAPL260320C00200000", "quantity": 2},
        ]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 1
        assert unmanaged[0]["symbol"] == "AAPL260320C00200000"

    def test_all_managed(self, tracker, sample_bracket):
        tracker.add_position(sample_bracket)
        broker_positions = [{"symbol": "SPY260220C00600000", "quantity": 1}]

        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 0

    def test_empty_tracker(self, tracker):
        broker_positions = [{"symbol": "SPY260220C00600000", "quantity": 1}]
        unmanaged = tracker.get_unmanaged_positions(broker_positions)
        assert len(unmanaged) == 1


class TestStatePersistence:
    def test_persist_and_reload(self, state_file, sample_bracket):
        """Add position, create new tracker from same file, verify it loads."""
        tracker1 = PositionTracker(state_file)
        tracker1.add_position(sample_bracket)

        # Create a new tracker from the same file
        tracker2 = PositionTracker(state_file)
        result = tracker2.get_position("SPY260220C00600000")

        assert result is not None
        assert result.entry_price == 5.00
        assert result.profit_target_price == 6.00
        assert result.stop_loss_price == 4.50
        assert result.profit_order_id == 100001
        assert result.stop_order_id == 100002
        assert result.status == "active"

    def test_empty_state_on_first_run(self, state_file):
        """No state file should start with empty positions."""
        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []

    def test_corrupt_state_file_handled(self, state_file):
        """Corrupt JSON should log warning and start empty."""
        state_file.write_text("NOT VALID JSON {{{")

        tracker = PositionTracker(state_file)
        assert tracker.get_active_positions() == []
        assert tracker.get_position("anything") is None


class TestProfileKeyPersistence:
    """Tests for profile_key field in state serialization."""

    def test_roundtrip_with_profile_key(self, state_file):
        """profile_key should survive save/load cycle."""
        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=1.50,
            entry_quantity=1,
            profit_target_price=1.95,
            stop_loss_price=0.75,
            profit_order_id=100001,
            stop_order_id=100002,
            profile_key="index_etf_call_cheap",
            status="active",
        )

        tracker1 = PositionTracker(state_file)
        tracker1.add_position(bracket)

        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260220C00600000")
        assert loaded is not None
        assert loaded.profile_key == "index_etf_call_cheap"

    def test_load_old_state_without_profile_key(self, state_file):
        """State files from V1 (no profile_key) should load with profile_key=None."""
        old_state = {
            "SPY260220C00600000": {
                "position_symbol": "SPY260220C00600000",
                "entry_price": 5.00,
                "entry_quantity": 1,
                "profit_target_price": 6.00,
                "stop_loss_price": 4.50,
                "profit_order_id": 100001,
                "stop_order_id": 100002,
                "status": "active",
                "created_at": "2026-02-22T14:30:00",
            }
        }
        state_file.write_text(json.dumps(old_state))

        tracker = PositionTracker(state_file)
        loaded = tracker.get_position("SPY260220C00600000")
        assert loaded is not None
        assert loaded.profile_key is None
        assert loaded.entry_price == 5.00


class TestVixFieldPersistence:
    """Tests for vix_regime and vix_at_entry field serialization."""

    def test_roundtrip_with_vix_fields(self, state_file):
        """vix_regime and vix_at_entry should survive save/load cycle."""
        bracket = ExitBracket(
            position_symbol="SPY260228P00590000",
            entry_price=1.50,
            entry_quantity=1,
            profit_target_price=1.80,
            stop_loss_price=0.90,
            profit_order_id=100001,
            stop_order_id=100002,
            profile_key="index_etf_put_cheap",
            vix_regime="elevated",
            vix_at_entry=20.3,
            status="active",
        )

        tracker1 = PositionTracker(state_file)
        tracker1.add_position(bracket)

        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260228P00590000")
        assert loaded is not None
        assert loaded.vix_regime == "elevated"
        assert loaded.vix_at_entry == 20.3
        assert loaded.profile_key == "index_etf_put_cheap"

    def test_load_old_state_without_vix_fields(self, state_file):
        """State files from before VIX integration load with vix fields as None."""
        old_state = {
            "SPY260220C00600000": {
                "position_symbol": "SPY260220C00600000",
                "entry_price": 5.00,
                "entry_quantity": 1,
                "profit_target_price": 6.00,
                "stop_loss_price": 4.50,
                "profit_order_id": 100001,
                "stop_order_id": 100002,
                "profile_key": "index_etf_call_cheap",
                "status": "active",
                "created_at": "2026-02-22T14:30:00",
            }
        }
        state_file.write_text(json.dumps(old_state))

        tracker = PositionTracker(state_file)
        loaded = tracker.get_position("SPY260220C00600000")
        assert loaded is not None
        assert loaded.vix_regime is None
        assert loaded.vix_at_entry is None
        assert loaded.profile_key == "index_etf_call_cheap"

    def test_vix_fields_in_json_output(self, state_file):
        """Verify vix fields are written to the JSON state file."""
        bracket = ExitBracket(
            position_symbol="QQQ260228C00510000",
            entry_price=2.00,
            entry_quantity=1,
            profit_target_price=2.30,
            stop_loss_price=1.30,
            vix_regime="dangerous",
            vix_at_entry=25.7,
            status="active",
        )

        tracker = PositionTracker(state_file)
        tracker.add_position(bracket)

        with open(state_file) as f:
            data = json.load(f)

        entry = data["QQQ260228C00510000"]
        assert entry["vix_regime"] == "dangerous"
        assert entry["vix_at_entry"] == 25.7


class TestTrailingFieldPersistence:
    """Tests for trailing stop field serialization."""

    def test_roundtrip_with_trailing_fields(self, state_file):
        """All trailing stop fields should survive save/load cycle."""
        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.50,
            stop_loss_price=2.50,
            profit_order_id=100001,
            stop_order_id=100002,
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.68,
            trailing_activation_pct=0.10,
            trailing_distance_pct=0.15,
            trailing_activated_at=datetime(2026, 3, 1, 15, 0, 0),
            trailing_stop_order_id=300001,
        )

        tracker1 = PositionTracker(state_file)
        tracker1.add_position(bracket)

        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260301C00610000")
        assert loaded is not None
        assert loaded.trailing_stop_active is True
        assert loaded.trailing_stop_price == 4.68
        assert loaded.trailing_activation_pct == 0.10
        assert loaded.trailing_distance_pct == 0.15
        assert loaded.trailing_activated_at == datetime(2026, 3, 1, 15, 0, 0)
        assert loaded.trailing_stop_order_id == 300001
        assert loaded.status == "trailing"

    def test_load_old_state_without_trailing_fields(self, state_file):
        """State files from before Phase 3 load with trailing defaults."""
        old_state = {
            "SPY260220C00600000": {
                "position_symbol": "SPY260220C00600000",
                "entry_price": 5.00,
                "entry_quantity": 1,
                "profit_target_price": 6.00,
                "stop_loss_price": 4.50,
                "profit_order_id": 100001,
                "stop_order_id": 100002,
                "profile_key": "index_etf_call_cheap",
                "vix_regime": "normal",
                "vix_at_entry": 16.5,
                "status": "active",
                "created_at": "2026-02-22T14:30:00",
                "mfe_price": 5.50,
                "mae_price": 4.80,
                "mfe_pct": 0.10,
                "mae_pct": -0.04,
                "current_price": 5.30,
                "last_price_update": "2026-02-22T15:00:00",
            }
        }
        state_file.write_text(json.dumps(old_state))

        tracker = PositionTracker(state_file)
        loaded = tracker.get_position("SPY260220C00600000")
        assert loaded is not None
        assert loaded.trailing_stop_active is False
        assert loaded.trailing_stop_price is None
        assert loaded.trailing_activation_pct is None
        assert loaded.trailing_distance_pct is None
        assert loaded.trailing_activated_at is None
        assert loaded.trailing_stop_order_id is None
        # Existing fields still work
        assert loaded.entry_price == 5.00
        assert loaded.mfe_price == 5.50

    def test_trailing_status_included_in_active_positions(self, state_file):
        """Brackets with status='trailing' should appear in get_active_positions()."""
        trailing = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.50,
            stop_loss_price=2.50,
            status="trailing",
            trailing_stop_active=True,
        )
        active = ExitBracket(
            position_symbol="QQQ260301P00500000",
            entry_price=3.00,
            entry_quantity=2,
            profit_target_price=3.90,
            stop_loss_price=1.50,
            status="active",
        )

        tracker = PositionTracker(state_file)
        tracker.add_position(trailing)
        tracker.add_position(active)

        positions = tracker.get_active_positions()
        symbols = [b.position_symbol for b in positions]
        assert "SPY260301C00610000" in symbols
        assert "QQQ260301P00500000" in symbols
        assert len(positions) == 2


class TestPriceFieldPersistence:
    """Tests for MFE/MAE price monitoring field serialization."""

    def test_roundtrip_with_price_fields(self, state_file):
        """MFE/MAE and price fields should survive save/load cycle."""
        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=3.00,
            entry_quantity=2,
            profit_target_price=3.60,
            stop_loss_price=2.70,
            profit_order_id=100001,
            stop_order_id=100002,
            status="active",
            mfe_price=4.20,
            mae_price=2.50,
            mfe_pct=0.40,
            mae_pct=-0.1667,
            current_price=3.80,
            last_price_update=datetime(2026, 3, 1, 14, 35, 0),
        )

        tracker1 = PositionTracker(state_file)
        tracker1.add_position(bracket)

        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260301C00610000")
        assert loaded is not None
        assert loaded.mfe_price == 4.20
        assert loaded.mae_price == 2.50
        assert loaded.mfe_pct == 0.40
        assert loaded.mae_pct == -0.1667
        assert loaded.current_price == 3.80
        assert loaded.last_price_update == datetime(2026, 3, 1, 14, 35, 0)

    def test_load_old_state_without_price_fields(self, state_file):
        """State files from before PriceMonitor load with price fields as None."""
        old_state = {
            "SPY260220C00600000": {
                "position_symbol": "SPY260220C00600000",
                "entry_price": 5.00,
                "entry_quantity": 1,
                "profit_target_price": 6.00,
                "stop_loss_price": 4.50,
                "profit_order_id": 100001,
                "stop_order_id": 100002,
                "profile_key": "index_etf_call_cheap",
                "vix_regime": "normal",
                "vix_at_entry": 16.5,
                "status": "active",
                "created_at": "2026-02-22T14:30:00",
            }
        }
        state_file.write_text(json.dumps(old_state))

        tracker = PositionTracker(state_file)
        loaded = tracker.get_position("SPY260220C00600000")
        assert loaded is not None
        assert loaded.mfe_price is None
        assert loaded.mae_price is None
        assert loaded.mfe_pct is None
        assert loaded.mae_pct is None
        assert loaded.current_price is None
        assert loaded.last_price_update is None
        # Existing fields still work
        assert loaded.entry_price == 5.00
        assert loaded.vix_regime == "normal"

    def test_persist_public_method(self, state_file):
        """persist() should write current state to disk."""
        bracket = ExitBracket(
            position_symbol="SPY260301C00610000",
            entry_price=3.00,
            entry_quantity=2,
            profit_target_price=3.60,
            stop_loss_price=2.70,
            status="active",
        )

        tracker = PositionTracker(state_file)
        tracker.add_position(bracket)

        # Mutate the bracket directly (as PriceMonitor would)
        bracket.mfe_price = 3.50
        bracket.current_price = 3.50
        tracker.persist()

        # Reload from disk
        tracker2 = PositionTracker(state_file)
        loaded = tracker2.get_position("SPY260301C00610000")
        assert loaded is not None
        assert loaded.mfe_price == 3.50
        assert loaded.current_price == 3.50


class TestParseOccExpiration:
    def test_spy_call(self):
        assert parse_occ_expiration("SPY260312C00580000") == date(2026, 3, 12)

    def test_qqq_put(self):
        assert parse_occ_expiration("QQQ260115P00490000") == date(2026, 1, 15)

    def test_long_root(self):
        assert parse_occ_expiration("GOOGL260620C02500000") == date(2026, 6, 20)

    def test_non_occ_returns_none(self):
        assert parse_occ_expiration("AAPL") is None

    def test_empty_string_returns_none(self):
        assert parse_occ_expiration("") is None


class TestRemoveExpiredPositions:
    def test_removes_expired_position(self, state_file):
        bracket = ExitBracket(
            position_symbol="SPY260310C00680000",
            entry_price=2.24,
            entry_quantity=1,
            profit_target_price=2.80,
            stop_loss_price=1.46,
            status="active",
        )
        tracker = PositionTracker(state_file)
        tracker.add_position(bracket)

        removed = tracker.remove_expired_positions(today=date(2026, 3, 12))
        assert removed == ["SPY260310C00680000"]
        assert tracker.get_position("SPY260310C00680000") is None

    def test_keeps_unexpired_position(self, state_file):
        bracket = ExitBracket(
            position_symbol="SPY260315C00580000",
            entry_price=3.00,
            entry_quantity=1,
            profit_target_price=3.60,
            stop_loss_price=2.40,
            status="active",
        )
        tracker = PositionTracker(state_file)
        tracker.add_position(bracket)

        removed = tracker.remove_expired_positions(today=date(2026, 3, 12))
        assert removed == []
        assert tracker.get_position("SPY260315C00580000") is not None

    def test_keeps_same_day_position(self, state_file):
        """A position expiring today should NOT be removed."""
        bracket = ExitBracket(
            position_symbol="SPY260312C00580000",
            entry_price=3.00,
            entry_quantity=1,
            profit_target_price=3.60,
            stop_loss_price=2.40,
            status="active",
        )
        tracker = PositionTracker(state_file)
        tracker.add_position(bracket)

        removed = tracker.remove_expired_positions(today=date(2026, 3, 12))
        assert removed == []

    def test_mixed_expired_and_active(self, state_file):
        expired = ExitBracket(
            position_symbol="SPY260310C00680000",
            entry_price=2.24,
            entry_quantity=1,
            profit_target_price=2.80,
            stop_loss_price=1.46,
            status="active",
        )
        active = ExitBracket(
            position_symbol="QQQ260315P00490000",
            entry_price=1.50,
            entry_quantity=2,
            profit_target_price=1.80,
            stop_loss_price=1.05,
            status="active",
        )
        tracker = PositionTracker(state_file)
        tracker.add_position(expired)
        tracker.add_position(active)

        removed = tracker.remove_expired_positions(today=date(2026, 3, 12))
        assert removed == ["SPY260310C00680000"]
        assert tracker.get_position("QQQ260315P00490000") is not None

    def test_persists_after_removal(self, state_file):
        bracket = ExitBracket(
            position_symbol="SPY260310C00680000",
            entry_price=2.24,
            entry_quantity=1,
            profit_target_price=2.80,
            stop_loss_price=1.46,
            status="active",
        )
        tracker = PositionTracker(state_file)
        tracker.add_position(bracket)

        tracker.remove_expired_positions(today=date(2026, 3, 12))

        # Reload and verify removal was persisted
        tracker2 = PositionTracker(state_file)
        assert tracker2.get_position("SPY260310C00680000") is None

    def test_no_positions_returns_empty(self, state_file):
        tracker = PositionTracker(state_file)
        assert tracker.remove_expired_positions(today=date(2026, 3, 12)) == []
