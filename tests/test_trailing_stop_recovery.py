"""Trailing stop recovery tests for GUARDIAN.

Validates startup recovery when a bracket has trailing_stop_active=True
but trailing_stop_order_id=None (placement or ratchet failed).
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.exit_manager import ExitBracket
from guardian.position_tracker import PositionTracker


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_trailing_bracket(
    symbol="SPY260220C00600000",
    entry_price=5.00,
    quantity=1,
    stop_loss=4.50,
    mfe_price=5.60,
    trailing_stop_price=5.32,
    trailing_distance_pct=0.05,
    trailing_stop_order_id=None,
    trailing_stop_active=True,
    status="trailing",
):
    """Build a bracket in trailing state (no order ID = needs recovery)."""
    return ExitBracket(
        position_symbol=symbol,
        entry_price=entry_price,
        entry_quantity=quantity,
        profit_target_price=6.00,
        stop_loss_price=stop_loss,
        status=status,
        trailing_stop_active=trailing_stop_active,
        trailing_stop_price=trailing_stop_price,
        trailing_distance_pct=trailing_distance_pct,
        trailing_stop_order_id=trailing_stop_order_id,
        mfe_price=mfe_price,
        created_at=datetime.now(),
    )


async def _run_recovery(tracker, client, config_dry_run=False, monitor=None):
    """Execute the same recovery logic used in run_guardian.py."""
    for bracket in tracker.get_active_positions():
        if not (bracket.trailing_stop_active and bracket.trailing_stop_order_id is None):
            continue
        symbol = bracket.position_symbol
        if bracket.trailing_stop_price and bracket.trailing_stop_price > 0:
            recovery_price = bracket.trailing_stop_price
        elif bracket.mfe_price and bracket.trailing_distance_pct:
            recovery_price = round(
                bracket.mfe_price * (1 - bracket.trailing_distance_pct), 2
            )
        else:
            recovery_price = bracket.stop_loss_price
        recovery_price = max(recovery_price, bracket.stop_loss_price)

        if config_dry_run:
            bracket.trailing_stop_price = recovery_price
            bracket.trailing_stop_order_id = 0
            tracker.persist()
            continue
        try:
            resp = await client.place_stop_order(
                option_symbol=symbol,
                quantity=bracket.entry_quantity,
                stop_price=recovery_price,
            )
            order_id = resp.get("order", {}).get("id")
            bracket.trailing_stop_price = recovery_price
            bracket.trailing_stop_order_id = order_id
            if monitor and order_id:
                monitor.register_managed_order(order_id)
            tracker.persist()
        except Exception:
            pass  # logged as CRITICAL in production


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestTrailingStopRecovery:
    """Recovery when trailing_stop_active=True but order_id is None."""

    async def test_recovery_places_stop_at_persisted_price(self, tmp_path):
        """State 1: trailing_stop_price exists -- use it directly."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket(trailing_stop_price=5.32)
        tracker.add_position(bracket)

        client = AsyncMock()
        client.place_stop_order.return_value = {"order": {"id": 999}}

        await _run_recovery(tracker, client)

        client.place_stop_order.assert_called_once_with(
            option_symbol="SPY260220C00600000",
            quantity=1,
            stop_price=5.32,
        )
        assert bracket.trailing_stop_order_id == 999
        assert bracket.trailing_stop_price == 5.32

    async def test_recovery_recalculates_when_price_is_none(self, tmp_path):
        """State 2: trailing_stop_price=None -- recalculate from mfe + distance."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket(
            trailing_stop_price=None,
            mfe_price=5.60,
            trailing_distance_pct=0.05,
        )
        tracker.add_position(bracket)

        client = AsyncMock()
        client.place_stop_order.return_value = {"order": {"id": 888}}

        await _run_recovery(tracker, client)

        # 5.60 * (1 - 0.05) = 5.32
        expected = 5.32
        client.place_stop_order.assert_called_once()
        actual_price = client.place_stop_order.call_args.kwargs["stop_price"]
        assert actual_price == expected
        assert bracket.trailing_stop_order_id == 888

    async def test_recovery_floors_at_original_stop_loss(self, tmp_path):
        """Recovery price never goes below original stop loss."""
        tracker = PositionTracker(tmp_path / "state.json")
        # mfe barely above entry, distance would push stop below stop_loss
        bracket = _make_trailing_bracket(
            trailing_stop_price=None,
            mfe_price=4.60,
            trailing_distance_pct=0.05,
            stop_loss=4.50,
        )
        tracker.add_position(bracket)

        client = AsyncMock()
        client.place_stop_order.return_value = {"order": {"id": 777}}

        await _run_recovery(tracker, client)

        # 4.60 * 0.95 = 4.37, but floor at 4.50
        actual_price = client.place_stop_order.call_args.kwargs["stop_price"]
        assert actual_price == 4.50

    async def test_recovery_failure_does_not_crash(self, tmp_path):
        """If place_stop_order throws, startup continues."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket()
        tracker.add_position(bracket)

        client = AsyncMock()
        client.place_stop_order.side_effect = Exception("broker error")

        # Should not raise
        await _run_recovery(tracker, client)

        # Order ID still None (recovery failed)
        assert bracket.trailing_stop_order_id is None

    async def test_dry_run_skips_order_placement(self, tmp_path):
        """Dry-run mode sets order_id=0 without calling broker."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket(trailing_stop_price=5.32)
        tracker.add_position(bracket)

        client = AsyncMock()

        await _run_recovery(tracker, client, config_dry_run=True)

        client.place_stop_order.assert_not_called()
        assert bracket.trailing_stop_order_id == 0
        assert bracket.trailing_stop_price == 5.32

    async def test_skips_healthy_trailing_brackets(self, tmp_path):
        """Brackets with a valid trailing_stop_order_id are not touched."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket(trailing_stop_order_id=12345)
        tracker.add_position(bracket)

        client = AsyncMock()

        await _run_recovery(tracker, client)

        client.place_stop_order.assert_not_called()

    async def test_skips_non_trailing_brackets(self, tmp_path):
        """Active brackets (not trailing) are not touched."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket(
            trailing_stop_active=False,
            trailing_stop_order_id=None,
            status="active",
        )
        tracker.add_position(bracket)

        client = AsyncMock()

        await _run_recovery(tracker, client)

        client.place_stop_order.assert_not_called()

    async def test_multiple_positions_mixed_states(self, tmp_path):
        """Multiple positions: some need recovery, some don't."""
        tracker = PositionTracker(tmp_path / "state.json")

        # Needs recovery
        b1 = _make_trailing_bracket(
            symbol="SPY260220C00600000", trailing_stop_price=5.32
        )
        # Healthy (has order ID)
        b2 = _make_trailing_bracket(
            symbol="QQQ260220C00500000", trailing_stop_order_id=111
        )
        # Not trailing
        b3 = _make_trailing_bracket(
            symbol="AAPL260220C00200000",
            trailing_stop_active=False,
            status="active",
        )
        tracker.add_position(b1)
        tracker.add_position(b2)
        tracker.add_position(b3)

        client = AsyncMock()
        client.place_stop_order.return_value = {"order": {"id": 222}}

        await _run_recovery(tracker, client)

        # Only b1 should trigger recovery
        assert client.place_stop_order.call_count == 1
        assert b1.trailing_stop_order_id == 222
        assert b2.trailing_stop_order_id == 111  # unchanged

    async def test_recovery_registers_with_monitor(self, tmp_path):
        """Recovered order ID is registered with AccountMonitor."""
        tracker = PositionTracker(tmp_path / "state.json")
        bracket = _make_trailing_bracket(trailing_stop_price=5.32)
        tracker.add_position(bracket)

        client = AsyncMock()
        client.place_stop_order.return_value = {"order": {"id": 555}}
        monitor = MagicMock()

        await _run_recovery(tracker, client, monitor=monitor)

        monitor.register_managed_order.assert_called_once_with(555)
