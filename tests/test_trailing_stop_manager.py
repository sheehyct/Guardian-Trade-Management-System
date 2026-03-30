"""Tests for TrailingStopManager — Phase 3 trailing stop activation and ratcheting."""

import asyncio
from datetime import datetime

import pytest
from unittest.mock import AsyncMock, MagicMock

from guardian.exit_manager import ExitBracket
from guardian.tradier_client import TradierAPIError
from guardian.trailing_stop_manager import TrailingStopManager


def _make_bracket(**overrides) -> ExitBracket:
    """Helper to create an ExitBracket with trailing-ready defaults."""
    defaults = dict(
        position_symbol="SPY260301C00610000",
        entry_price=5.00,
        entry_quantity=1,
        profit_target_price=6.50,
        stop_loss_price=2.50,
        profit_order_id=100001,
        stop_order_id=100002,
        oco_order_id=99999,
        status="active",
        trailing_activation_pct=0.10,
        trailing_distance_pct=0.15,
        mfe_price=5.00,
        mae_price=5.00,
        mfe_pct=0.0,
        mae_pct=0.0,
        created_at=datetime(2026, 3, 1, 14, 30, 0),
    )
    defaults.update(overrides)
    return ExitBracket(**defaults)


def _make_manager(dry_run=False, cancel_ok=True, stop_response=None):
    """Create a TrailingStopManager with mocked dependencies."""
    mock_client = MagicMock()
    mock_client.cancel_order = AsyncMock(return_value=True)
    if not cancel_ok:
        mock_client.cancel_order = AsyncMock(
            side_effect=TradierAPIError(500, "cancel failed")
        )
    mock_client.place_stop_order = AsyncMock(
        return_value=stop_response or {"order": {"id": 300001}}
    )

    mock_tracker = MagicMock()
    mock_tracker.persist = MagicMock()

    mock_monitor = MagicMock()
    mock_monitor.register_managed_order = MagicMock()

    manager = TrailingStopManager(
        mock_client, mock_tracker, account_monitor=mock_monitor,
        dry_run=dry_run,
    )
    return manager, mock_client, mock_tracker, mock_monitor


class TestEvaluateSkipConditions:
    """Tests that evaluate() correctly skips non-eligible brackets."""

    def test_skip_bracket_without_trailing_config(self):
        """Brackets without trailing params should be ignored."""
        manager, *_ = _make_manager()
        bracket = _make_bracket(trailing_activation_pct=None, trailing_distance_pct=None)
        bracket.mfe_pct = 0.50  # Well above any threshold

        manager.evaluate(bracket)

        assert bracket.trailing_stop_active is False

    def test_skip_pending_bracket(self):
        """Pending brackets should not be evaluated."""
        manager, *_ = _make_manager()
        bracket = _make_bracket(status="pending", mfe_pct=0.50)

        manager.evaluate(bracket)

        assert bracket.trailing_stop_active is False

    def test_skip_completed_bracket(self):
        """Completed brackets should not be evaluated."""
        manager, *_ = _make_manager()
        bracket = _make_bracket(status="completed", mfe_pct=0.50)

        manager.evaluate(bracket)

        assert bracket.trailing_stop_active is False

    def test_skip_when_mfe_below_threshold(self):
        """MFE below activation threshold should not trigger."""
        manager, *_ = _make_manager()
        bracket = _make_bracket(mfe_pct=0.05)  # 5% < 10% threshold

        manager.evaluate(bracket)

        assert bracket.trailing_stop_active is False


class TestActivation:
    """Tests for trailing stop activation logic."""

    @pytest.mark.asyncio
    async def test_activation_when_mfe_crosses_threshold(self):
        """MFE >= activation_pct should trigger trailing stop activation."""
        manager, mock_client, mock_tracker, mock_monitor = _make_manager()
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)

        # Let the created task complete
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        assert bracket.trailing_stop_active is True
        assert bracket.status == "trailing"
        assert bracket.trailing_stop_order_id == 300001
        assert bracket.trailing_activated_at is not None
        mock_client.cancel_order.assert_any_call(100001)  # profit leg
        mock_client.cancel_order.assert_any_call(100002)  # stop leg
        mock_client.place_stop_order.assert_called_once()
        mock_tracker.persist.assert_called()
        mock_monitor.register_managed_order.assert_called_with(300001)

    @pytest.mark.asyncio
    async def test_initial_stop_never_below_original_stop_loss(self):
        """Initial trailing stop should be max(mfe*(1-dist), original_stop)."""
        manager, mock_client, *_ = _make_manager()
        # MFE=5.60, distance=15% -> trailing stop = 5.60*0.85 = 4.76
        # Original stop = 2.50 -> 4.76 > 2.50, so use 4.76
        bracket = _make_bracket(
            mfe_pct=0.12, mfe_price=5.60, stop_loss_price=2.50,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        # 5.60 * 0.85 = 4.76
        call_args = mock_client.place_stop_order.call_args
        assert call_args.kwargs["stop_price"] == 4.76

    @pytest.mark.asyncio
    async def test_initial_stop_floors_at_original_stop(self):
        """When calculated trailing stop is below original stop, use original."""
        manager, mock_client, *_ = _make_manager()
        # MFE just barely crossed threshold: 5.50 * 0.85 = 4.675
        # But original stop_loss is 4.80 -> use 4.80
        bracket = _make_bracket(
            mfe_pct=0.10, mfe_price=5.50, stop_loss_price=4.80,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        call_args = mock_client.place_stop_order.call_args
        assert call_args.kwargs["stop_price"] == 4.80

    @pytest.mark.asyncio
    async def test_cancel_failure_aborts_activation(self):
        """If OCO cancel fails (non-400), abort activation and keep static bracket."""
        manager, mock_client, mock_tracker, _ = _make_manager(cancel_ok=False)
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        # Activation should be aborted
        assert bracket.trailing_stop_active is False
        assert bracket.status == "active"  # unchanged
        mock_client.place_stop_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_400_ignored_during_activation(self):
        """400 errors on OCO cancel are ignored (already filled/cancelled)."""
        manager, mock_client, mock_tracker, mock_monitor = _make_manager()
        mock_client.cancel_order = AsyncMock(
            side_effect=TradierAPIError(400, "already cancelled")
        )
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        # Should succeed despite 400 errors on cancel
        assert bracket.trailing_stop_active is True
        assert bracket.status == "trailing"

    @pytest.mark.asyncio
    async def test_stop_placement_failure_marks_trailing_for_recovery(self):
        """If stop placement fails, mark as trailing so recovery can detect."""
        manager, mock_client, mock_tracker, _ = _make_manager()
        mock_client.place_stop_order = AsyncMock(
            side_effect=Exception("network error")
        )
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        # Marked as trailing for recovery, but no order ID
        assert bracket.trailing_stop_active is True
        assert bracket.status == "trailing"
        assert bracket.trailing_stop_order_id is None
        mock_tracker.persist.assert_called()


class TestRatchet:
    """Tests for trailing stop ratchet-up logic."""

    @pytest.mark.asyncio
    async def test_ratchet_up_on_higher_mfe(self):
        """When MFE increases, trailing stop should ratchet up."""
        manager, mock_client, mock_tracker, mock_monitor = _make_manager()
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.68,
            trailing_stop_order_id=300001,
            mfe_price=6.00,  # MFE moved up from 5.50 to 6.00
            mfe_pct=0.20,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        # New stop = 6.00 * 0.85 = 5.10, which is > 4.68
        assert bracket.trailing_stop_price == 5.10
        mock_client.cancel_order.assert_called_once_with(300001)
        mock_client.place_stop_order.assert_called_once()
        call_args = mock_client.place_stop_order.call_args
        assert call_args.kwargs["stop_price"] == 5.10

    @pytest.mark.asyncio
    async def test_no_ratchet_when_new_stop_not_higher(self):
        """Stop should never ratchet down."""
        manager, mock_client, *_ = _make_manager()
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=5.10,
            trailing_stop_order_id=300001,
            mfe_price=6.00,  # Same MFE, same calculated stop
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)

        # 6.00 * 0.85 = 5.10 which is NOT greater than current 5.10
        mock_client.cancel_order.assert_not_called()
        mock_client.place_stop_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_ratchet_cancel_failure_keeps_current_stop(self):
        """If cancel of old stop fails, keep current stop level."""
        manager, mock_client, mock_tracker, _ = _make_manager()
        mock_client.cancel_order = AsyncMock(
            side_effect=TradierAPIError(500, "server error")
        )
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.68,
            trailing_stop_order_id=300001,
            mfe_price=6.00,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        tasks = [t for t in manager._pending_tasks]
        for task in tasks:
            await task

        # Stop price should be unchanged
        assert bracket.trailing_stop_price == 4.68
        assert bracket.trailing_stop_order_id == 300001
        mock_client.place_stop_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_ratchet_placement_failure_clears_stale_order_id(self):
        """If new stop placement fails after cancel, clear stale order ID."""
        manager, mock_client, mock_tracker, _ = _make_manager()
        mock_client.place_stop_order = AsyncMock(
            side_effect=Exception("network error")
        )
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.68,
            trailing_stop_order_id=300001,
            mfe_price=6.00,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        tasks = [t for t in manager._pending_tasks]
        for task in tasks:
            await task

        # Stale order ID and price should be cleared
        assert bracket.trailing_stop_order_id is None
        assert bracket.trailing_stop_price is None
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_ratchet_new_order_registered_with_monitor(self):
        """New trailing stop order ID should be registered with AccountMonitor."""
        manager, mock_client, mock_tracker, mock_monitor = _make_manager(
            stop_response={"order": {"id": 300002}}
        )
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.68,
            trailing_stop_order_id=300001,
            mfe_price=6.00,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        mock_monitor.register_managed_order.assert_called_with(300002)
        assert bracket.trailing_stop_order_id == 300002


class TestDryRun:
    """Tests for dry-run mode behavior."""

    @pytest.mark.asyncio
    async def test_dry_run_activation(self):
        """In dry-run mode, trailing stop should activate with order_id=0."""
        manager, mock_client, mock_tracker, _ = _make_manager(dry_run=True)
        # Dry-run returns {"dry_run": True, ...} with no "order" key
        mock_client.place_stop_order = AsyncMock(
            return_value={"dry_run": True, "method": "POST", "path": "/orders"}
        )
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        assert bracket.trailing_stop_active is True
        assert bracket.status == "trailing"
        assert bracket.trailing_stop_order_id == 0


class TestSetMonitor:
    """Tests for deferred monitor wiring."""

    def test_set_monitor(self):
        """set_monitor should update the internal reference."""
        manager, *_ = _make_manager()
        new_monitor = MagicMock()
        manager.set_monitor(new_monitor)
        assert manager._monitor is new_monitor

    @pytest.mark.asyncio
    async def test_activation_without_monitor(self):
        """Activation should work even if no monitor is set (no crash)."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(return_value=True)
        mock_client.place_stop_order = AsyncMock(
            return_value={"order": {"id": 300001}}
        )
        mock_tracker = MagicMock()
        mock_tracker.persist = MagicMock()

        manager = TrailingStopManager(mock_client, mock_tracker)
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        assert bracket.trailing_stop_active is True


class TestCrashRecovery:
    """Tests for trailing state persistence across restarts."""

    @pytest.mark.asyncio
    async def test_trailing_state_persisted_on_activation(self):
        """Activation should call tracker.persist() to save trailing state."""
        manager, _, mock_tracker, _ = _make_manager()
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_trailing_state_persisted_on_ratchet(self):
        """Ratchet should call tracker.persist() to save new stop level."""
        manager, _, mock_tracker, _ = _make_manager()
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.68,
            trailing_stop_order_id=300001,
            mfe_price=6.00,
        )

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_evaluate_resumes_trailing_bracket(self):
        """A bracket loaded from state with trailing_stop_active=True should
        still be evaluated for ratcheting."""
        manager, mock_client, *_ = _make_manager()
        # Simulate a bracket that was mid-trail on crash
        bracket = _make_bracket(
            status="trailing",
            trailing_stop_active=True,
            trailing_stop_price=4.50,
            trailing_stop_order_id=300001,
            mfe_price=5.50,  # current MFE: 5.50 * 0.85 = 4.675 > 4.50
        )

        manager.evaluate(bracket)

        # Should have dispatched a ratchet task
        assert len(manager._pending_tasks) == 1

        # Wait for it to complete
        for task in list(manager._pending_tasks):
            await task

        # Verify ratchet happened: 5.50 * 0.85 = 4.675 -> round(4.675, 2) = 4.68
        assert bracket.trailing_stop_price == round(5.50 * 0.85, 2)


class TestConcurrencyGuard:
    """Tests for in-flight concurrency guard."""

    @pytest.mark.asyncio
    async def test_no_duplicate_activation(self):
        """Second evaluate() should not dispatch duplicate activation."""
        manager, mock_client, *_ = _make_manager()
        # Slow cancel so the task is still in-flight
        async def _slow_cancel(_):
            await asyncio.sleep(0.1)

        mock_client.cancel_order = AsyncMock(side_effect=_slow_cancel)
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        manager.evaluate(bracket)  # Should be skipped (in-flight)

        # Only one task should be created
        assert len(manager._pending_tasks) == 1

        for task in list(manager._pending_tasks):
            await task

    @pytest.mark.asyncio
    async def test_in_flight_cleared_after_completion(self):
        """After task completes, symbol should be removed from in-flight set."""
        manager, mock_client, *_ = _make_manager()
        bracket = _make_bracket(mfe_pct=0.12, mfe_price=5.60)

        manager.evaluate(bracket)
        for task in list(manager._pending_tasks):
            await task

        assert bracket.position_symbol not in manager._in_flight


class TestActivationExactThreshold:
    """Edge case: MFE exactly at activation threshold."""

    @pytest.mark.asyncio
    async def test_activation_at_exact_threshold(self):
        """MFE exactly equal to activation_pct should trigger activation."""
        manager, mock_client, *_ = _make_manager()
        bracket = _make_bracket(mfe_pct=0.10, mfe_price=5.50)  # Exactly 10%

        manager.evaluate(bracket)
        await asyncio.sleep(0.05)
        for task in list(manager._pending_tasks):
            await task

        assert bracket.trailing_stop_active is True
        assert bracket.status == "trailing"
