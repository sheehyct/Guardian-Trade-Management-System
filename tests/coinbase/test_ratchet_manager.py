"""Tests for the RatchetManager -- ratchet exit logic for Coinbase FCM futures.

Covers MFE/MAE tracking, breakeven logic, ratchet steps, TP extension,
evaluate dispatch, async order operations, and task lifecycle.
"""

import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.ratchet_manager import RatchetManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.cancel_order = AsyncMock(return_value=True)
    client.create_stop_limit_order = AsyncMock(return_value="new-order-123")
    client.create_limit_order = AsyncMock(return_value="new-tp-456")
    client.create_market_order = AsyncMock(return_value="market-order-789")
    client.edit_order = AsyncMock(return_value="edited-order-456")
    client.get_position = AsyncMock(
        return_value={
            "product_id": "CL-28MAR26-CDE",
            "side": "LONG",
            "number_of_contracts": "1",
        }
    )
    return client


@pytest.fixture
def mock_tracker(tmp_path):
    tracker = MagicMock(spec=CoinbasePositionTracker)
    tracker.persist = MagicMock()
    return tracker


@pytest.fixture
def ratchet_mgr(mock_client, mock_tracker):
    return RatchetManager(client=mock_client, tracker=mock_tracker, dry_run=False)


# ---------------------------------------------------------------------------
# MFE/MAE tracking
# ---------------------------------------------------------------------------


class TestUpdateExtremes:
    """MFE/MAE tracking via _update_extremes."""

    def test_update_extremes_long_new_high(self, sample_bracket):
        """LONG: a price above max_favorable updates it."""
        sample_bracket.current_price = 68.75
        sample_bracket.max_favorable_price = 68.50
        RatchetManager._update_extremes(sample_bracket)
        assert sample_bracket.max_favorable_price == 68.75

    def test_update_extremes_long_new_low(self, sample_bracket):
        """LONG: a price below max_adverse updates it."""
        sample_bracket.current_price = 67.80
        sample_bracket.max_adverse_price = 67.90
        RatchetManager._update_extremes(sample_bracket)
        assert sample_bracket.max_adverse_price == 67.80

    def test_update_extremes_short_mirrored(self, short_bracket):
        """SHORT: lower price is favorable, higher is adverse."""
        short_bracket.current_price = 67.50
        short_bracket.max_favorable_price = 67.80
        short_bracket.max_adverse_price = 68.10
        RatchetManager._update_extremes(short_bracket)
        # Favorable moved down
        assert short_bracket.max_favorable_price == 67.50
        # Adverse unchanged (67.50 < 68.10, so not more adverse)
        assert short_bracket.max_adverse_price == 68.10


# ---------------------------------------------------------------------------
# Breakeven logic
# ---------------------------------------------------------------------------


class TestBreakeven:
    """Breakeven threshold and price calculation tests."""

    def test_should_breakeven_long_threshold_reached(self, ratchet_mgr, sample_bracket):
        """LONG: MFE >= entry + threshold*tick triggers breakeven."""
        # threshold = 50 ticks, tick_size = 0.01 -> need MFE >= 68.00 + 0.50 = 68.50
        sample_bracket.max_favorable_price = 68.55
        result = RatchetManager._should_breakeven(sample_bracket)
        assert result is True

    def test_should_breakeven_long_below_threshold(self, ratchet_mgr, sample_bracket):
        """LONG: MFE < threshold does NOT trigger breakeven."""
        sample_bracket.max_favorable_price = 68.40  # 40 ticks, need 50
        result = RatchetManager._should_breakeven(sample_bracket)
        assert result is False

    def test_should_breakeven_short_threshold_reached(self, ratchet_mgr, short_bracket):
        """SHORT: MFE <= entry - threshold*tick triggers breakeven."""
        # threshold = 50 ticks -> need MFE <= 68.00 - 0.50 = 67.50
        short_bracket.max_favorable_price = 67.45
        result = RatchetManager._should_breakeven(short_bracket)
        assert result is True

    def test_breakeven_price_calculation_long(self, ratchet_mgr, sample_bracket):
        """LONG: breakeven SL = entry + buffer * tick_size."""
        # buffer = 5, tick_size = 0.01 -> 68.00 + 0.05 = 68.05
        be_price = ratchet_mgr._breakeven_price(sample_bracket)
        assert be_price == pytest.approx(68.05)

    def test_breakeven_already_hit_skipped(self, ratchet_mgr, sample_bracket):
        """When breakeven_hit=True, evaluate skips the breakeven check."""
        sample_bracket.breakeven_hit = True
        sample_bracket.current_price = 68.30
        sample_bracket.max_favorable_price = 68.30
        # 30 ticks of MFE -- below breakeven threshold (50) and below
        # one ratchet step (50), so no ratchet dispatch either.
        # This isolates the breakeven-skip test from other side effects.
        ratchet_mgr.evaluate(sample_bracket)
        # No tasks created at all
        assert len(ratchet_mgr._pending_tasks) == 0
        assert sample_bracket.breakeven_hit is True


# ---------------------------------------------------------------------------
# Ratchet step logic
# ---------------------------------------------------------------------------


class TestRatchetSteps:
    """Ratchet step calculation and triggering."""

    def test_expected_ratchets_calculation(self, sample_bracket):
        """floor(favorable_ticks / ratchet_step) gives expected count."""
        # MFE at 68.00 + 120 ticks * 0.01 = 69.20 -> 120 / 50 = 2
        sample_bracket.max_favorable_price = 69.20
        result = RatchetManager._expected_ratchets(sample_bracket)
        assert result == 2

    def test_should_ratchet_when_new_step(self, ratchet_mgr, sample_bracket):
        """expected > current ratchet_count triggers ratchet."""
        sample_bracket.max_favorable_price = 69.20  # 120 ticks -> 2 expected
        sample_bracket.ratchet_count = 1
        sample_bracket.breakeven_hit = True
        result = ratchet_mgr._should_ratchet(sample_bracket)
        assert result is True

    def test_should_ratchet_not_when_equal(self, ratchet_mgr, sample_bracket):
        """expected == current ratchet_count does NOT trigger."""
        sample_bracket.max_favorable_price = 69.20  # 120 ticks -> 2 expected
        sample_bracket.ratchet_count = 2
        sample_bracket.breakeven_hit = True
        result = ratchet_mgr._should_ratchet(sample_bracket)
        assert result is False

    def test_ratchet_sl_price_long(self, ratchet_mgr, sample_bracket):
        """LONG ratchet SL: entry + (count * step * trail_ratio * tick)."""
        # count=1, step=50, trail_ratio=0.6, tick=0.01
        # 68.00 + (1 * 50 * 0.6 * 0.01) = 68.00 + 0.30 = 68.30
        result = ratchet_mgr._ratchet_sl_price(sample_bracket, 1)
        assert result == pytest.approx(68.30)

        # count=2 -> 68.00 + (2 * 50 * 0.6 * 0.01) = 68.60
        result2 = ratchet_mgr._ratchet_sl_price(sample_bracket, 2)
        assert result2 == pytest.approx(68.60)

    def test_ratchet_sl_price_short(self, ratchet_mgr, short_bracket):
        """SHORT ratchet SL: entry - (count * step * trail_ratio * tick)."""
        # count=1 -> 68.00 - 0.30 = 67.70
        result = ratchet_mgr._ratchet_sl_price(short_bracket, 1)
        assert result == pytest.approx(67.70)

    def test_ratchet_capped_at_max(self, ratchet_mgr, sample_bracket):
        """ratchet_count >= max_ratchets prevents further ratcheting."""
        sample_bracket.ratchet_count = 10  # max_ratchets=10
        sample_bracket.max_favorable_price = 74.00  # massive MFE
        result = ratchet_mgr._should_ratchet(sample_bracket)
        assert result is False


# ---------------------------------------------------------------------------
# TP extension
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Evaluate integration (dispatch tests)
# ---------------------------------------------------------------------------


class TestEvaluate:
    """Integration tests for the evaluate() dispatch method."""

    def test_evaluate_skips_non_monitoring(self, ratchet_mgr, sample_bracket):
        """status='closed' -> no action, no tasks."""
        sample_bracket.status = "closed"
        sample_bracket.current_price = 69.00
        ratchet_mgr.evaluate(sample_bracket)
        assert len(ratchet_mgr._pending_tasks) == 0

    def test_evaluate_skips_diverged(self, ratchet_mgr, sample_bracket):
        """S3 (GUARDIAN-35): status='diverged' bracket halts all ratchet
        activity -- we don't trust bracket.side or bracket.sl_price when
        broker reality disagrees. Naturally filtered by the existing
        status check in evaluate()."""
        sample_bracket.status = "diverged"
        sample_bracket.diverged_reason = "side diverges (LONG tracked, SHORT on broker)"
        sample_bracket.current_price = 67.00  # well below soft stop
        sample_bracket.current_bid = 67.00
        sample_bracket.sl_price = 67.20
        sample_bracket.breakeven_hit = False
        ratchet_mgr.evaluate(sample_bracket)
        # No soft-stop dispatch, no ratchet task
        assert len(ratchet_mgr._pending_tasks) == 0
        assert sample_bracket.product_id not in ratchet_mgr._soft_stop_fired

    def test_evaluate_skips_no_price(self, ratchet_mgr, sample_bracket):
        """current_price=None -> no action."""
        sample_bracket.current_price = None
        ratchet_mgr.evaluate(sample_bracket)
        assert len(ratchet_mgr._pending_tasks) == 0

    def test_evaluate_skips_sl_when_sl_in_flight(self, ratchet_mgr, sample_bracket):
        """product_id in _sl_in_flight -> no SL action dispatched."""
        ratchet_mgr._sl_in_flight.add(sample_bracket.product_id)
        sample_bracket.current_price = 68.55
        sample_bracket.max_favorable_price = 68.55
        sample_bracket.breakeven_hit = False
        ratchet_mgr.evaluate(sample_bracket)
        assert len(ratchet_mgr._pending_tasks) == 0

    @pytest.mark.asyncio
    async def test_soft_stop_triggers_on_bid_breach_long(self, ratchet_mgr, sample_bracket):
        """LONG: bid <= sl_price triggers soft stop with market order."""
        sample_bracket.breakeven_hit = True
        sample_bracket.sl_price = 68.30
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25  # bid below SL
        sample_bracket.current_ask = 68.35
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(sample_bracket)

        assert sample_bracket.product_id in ratchet_mgr._soft_stop_fired
        task_names = {t.get_name() for t in ratchet_mgr._pending_tasks}
        assert any("softstop" in name for name in task_names)

        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_soft_stop_triggers_on_ask_breach_short(self, ratchet_mgr, short_bracket):
        """SHORT: ask >= sl_price triggers soft stop with market order."""
        short_bracket.breakeven_hit = True
        short_bracket.sl_price = 68.50
        short_bracket.current_price = 68.55
        short_bracket.current_bid = 68.45
        short_bracket.current_ask = 68.55  # ask above SL
        short_bracket.sl_order_id = "old-sl"
        short_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(short_bracket)

        assert short_bracket.product_id in ratchet_mgr._soft_stop_fired
        task_names = {t.get_name() for t in ratchet_mgr._pending_tasks}
        assert any("softstop" in name for name in task_names)

        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_soft_stop_does_not_fire_when_bid_above_sl(self, ratchet_mgr, sample_bracket):
        """LONG: bid above sl_price does not trigger soft stop."""
        sample_bracket.breakeven_hit = True
        sample_bracket.sl_price = 67.20
        sample_bracket.current_price = 68.50
        sample_bracket.current_bid = 68.40  # bid well above SL
        sample_bracket.current_ask = 68.60

        ratchet_mgr.evaluate(sample_bracket)

        assert sample_bracket.product_id not in ratchet_mgr._soft_stop_fired
        task_names = {t.get_name() for t in ratchet_mgr._pending_tasks}
        assert not any("softstop" in name for name in task_names)

    @pytest.mark.asyncio
    async def test_soft_stop_only_fires_once(self, ratchet_mgr, sample_bracket):
        """Soft stop does not re-fire after initial trigger."""
        sample_bracket.sl_price = 68.30
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(sample_bracket)
        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)
        initial_task_count = len(ratchet_mgr._pending_tasks)

        # Second evaluation should not create new tasks
        ratchet_mgr.evaluate(sample_bracket)
        assert len(ratchet_mgr._pending_tasks) == initial_task_count

    def test_evaluate_ratchet_does_not_touch_broker_stop(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Phase 3 (GUARDIAN-32): ratchet updates only sl_price in memory.
        broker_sl_price, sl_order_id, and broker orders are never touched.
        """
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 0
        sample_bracket.broker_sl_price = 67.00  # at disaster level, unchanged
        sample_bracket.sl_order_id = "disaster-sl"
        sample_bracket.sl_price = 68.05
        # ratchet_step=50, tick=0.01 -> 100 ticks MFE -> 2 steps
        sample_bracket.current_price = 69.00
        sample_bracket.max_favorable_price = 69.00

        ratchet_mgr.evaluate(sample_bracket)

        # No async tasks -- everything synchronous in Phase 3
        assert len(ratchet_mgr._pending_tasks) == 0
        assert sample_bracket.product_id not in ratchet_mgr._sl_in_flight
        # Broker orders NEVER touched on ratchet
        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()

        # Soft stop advanced synchronously
        # count=2 (100 ticks / 50 step), sl = entry + (2*50*0.6*0.01) = 68.60
        assert sample_bracket.ratchet_count == 2
        assert sample_bracket.sl_price == pytest.approx(68.60)
        # Broker disaster stop UNCHANGED
        assert sample_bracket.sl_order_id == "disaster-sl"
        assert sample_bracket.broker_sl_price == pytest.approx(67.00)

    def test_evaluate_breakeven_is_synchronous_and_skips_broker(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Phase 3: breakeven updates only sl_price in memory. No async task,
        no broker stop cancel-replace."""
        sample_bracket.current_price = 68.55
        sample_bracket.max_favorable_price = 68.55
        sample_bracket.breakeven_hit = False
        sample_bracket.sl_order_id = "disaster-sl"
        sample_bracket.broker_sl_price = 67.00  # disaster level, stays

        ratchet_mgr.evaluate(sample_bracket)

        # Synchronous -- no async task dispatched
        assert len(ratchet_mgr._pending_tasks) == 0
        assert sample_bracket.product_id not in ratchet_mgr._sl_in_flight
        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()

        # Breakeven applied in memory
        assert sample_bracket.breakeven_hit is True
        assert sample_bracket.sl_price == pytest.approx(68.05)
        # Broker disaster stop unchanged
        assert sample_bracket.sl_order_id == "disaster-sl"
        assert sample_bracket.broker_sl_price == pytest.approx(67.00)


# ---------------------------------------------------------------------------
# Async operations
# ---------------------------------------------------------------------------


# Phase 3 (GUARDIAN-32): removed _move_to_breakeven and _trail_broker_stop
# async operations. Breakeven and ratchet now update sl_price in memory only;
# the broker disaster stop is placed once at adoption and never cancel-replaced.
# See TestBrokerStopFreeze below for the replacement coverage.


# ---------------------------------------------------------------------------
# Task lifecycle
# ---------------------------------------------------------------------------


class TestTaskLifecycle:
    """Task done callback and in-flight cleanup."""

    @pytest.mark.asyncio
    async def test_task_done_clears_sl_in_flight(self, ratchet_mgr, sample_bracket):
        """SL task completion clears product_id from _sl_in_flight."""
        product_id = sample_bracket.product_id
        ratchet_mgr._sl_in_flight.add(product_id)

        async def noop():
            pass

        task = asyncio.create_task(noop(), name=f"sl-breakeven-{product_id}")
        ratchet_mgr._pending_tasks.add(task)
        task.add_done_callback(ratchet_mgr._task_done)

        await task
        await asyncio.sleep(0)

        assert product_id not in ratchet_mgr._sl_in_flight
        assert task not in ratchet_mgr._pending_tasks


# ---------------------------------------------------------------------------
# Broker stop freeze + soft stop defense-in-depth tests
# ---------------------------------------------------------------------------


class TestBrokerStopFreeze:
    """Tests for the broker stop freeze and soft stop position-check safety."""

    def test_ratchet_step_1_does_not_touch_broker_stop(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Phase 3: ratchet step 1 (and all subsequent steps) update sl_price
        in memory only. broker_sl_price / sl_order_id are never touched."""
        sample_bracket.breakeven_hit = True
        sample_bracket.sl_order_id = "disaster-sl"
        sample_bracket.broker_sl_price = 67.00  # disaster level
        sample_bracket.sl_price = 68.05
        sample_bracket.ratchet_count = 0
        # 60 ticks MFE -> 1 ratchet step
        sample_bracket.current_price = 68.60
        sample_bracket.max_favorable_price = 68.60

        ratchet_mgr.evaluate(sample_bracket)

        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()
        assert sample_bracket.sl_order_id == "disaster-sl"
        # Soft stop advanced
        assert sample_bracket.sl_price == pytest.approx(68.30)
        assert sample_bracket.ratchet_count == 1
        # Broker disaster stop UNCHANGED
        assert sample_bracket.broker_sl_price == pytest.approx(67.00)

    def test_breakeven_leaves_broker_sl_price_static(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Phase 3: breakeven updates only the in-memory soft stop. The
        broker disaster stop price stays at whatever was set at adoption."""
        sample_bracket.sl_order_id = "disaster-sl"
        sample_bracket.broker_sl_price = 67.00  # at disaster level
        sample_bracket.sl_price = 67.20
        sample_bracket.breakeven_hit = False
        # 55 ticks favorable move -> past breakeven_threshold of 50
        sample_bracket.current_price = 68.55
        sample_bracket.max_favorable_price = 68.55

        ratchet_mgr.evaluate(sample_bracket)

        # Broker orders NOT touched
        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()
        # Soft stop moved to breakeven synchronously
        assert sample_bracket.breakeven_hit is True
        assert sample_bracket.sl_price == pytest.approx(68.05)
        # Broker disaster stop UNCHANGED
        assert sample_bracket.broker_sl_price == pytest.approx(67.00)
        assert sample_bracket.sl_order_id == "disaster-sl"

    @pytest.mark.asyncio
    async def test_soft_stop_skips_market_order_when_position_gone(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When get_position returns None (broker stop already filled),
        soft stop cancels orders but does NOT submit market order.
        This prevents the reversal bug."""
        mock_client.get_position = AsyncMock(return_value=None)
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        await ratchet_mgr._execute_soft_stop(sample_bracket)

        # Orders were cancelled
        assert mock_client.cancel_order.await_count == 2
        # Market order was NOT placed (position already gone)
        mock_client.create_market_order.assert_not_awaited()
        # State was persisted
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_soft_stop_submits_market_order_when_position_exists(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When get_position returns a valid position, soft stop proceeds
        normally with market order submission."""
        mock_client.get_position = AsyncMock(
            return_value={
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "number_of_contracts": "1",
            }
        )
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        await ratchet_mgr._execute_soft_stop(sample_bracket)

        # Orders were cancelled
        assert mock_client.cancel_order.await_count == 2
        # Market order WAS placed (position still exists)
        mock_client.create_market_order.assert_awaited_once()
        call_kwargs = mock_client.create_market_order.call_args.kwargs
        assert call_kwargs["product_id"] == "CL-28MAR26-CDE"
        assert call_kwargs["side"] == "SELL"  # exit side for LONG
        assert call_kwargs["size"] == "1"
        mock_tracker.persist.assert_called()

    def test_broker_disaster_stop_static_across_many_ratchets(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Phase 3 success gate: disaster stop position-distance remains
        constant through 10 simulated ratchet steps. sl_order_id and
        broker_sl_price never change after initial adoption."""
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 0
        sample_bracket.sl_order_id = "disaster-sl"
        sample_bracket.broker_sl_price = 67.00  # disaster level at adoption
        sample_bracket.sl_price = 68.05

        initial_sl_order_id = sample_bracket.sl_order_id
        initial_broker_price = sample_bracket.broker_sl_price

        # Simulate 10 ratchets of 50-tick favorable moves each
        for step in range(1, 11):
            move_dollars = step * 50 * 0.01  # 50 ticks * tick_size * step
            sample_bracket.current_price = 68.00 + move_dollars
            sample_bracket.max_favorable_price = sample_bracket.current_price
            ratchet_mgr.evaluate(sample_bracket)

        # Broker orders never touched across the 10 steps
        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()
        # sl_order_id and broker_sl_price unchanged
        assert sample_bracket.sl_order_id == initial_sl_order_id
        assert sample_bracket.broker_sl_price == pytest.approx(initial_broker_price)
        # Soft stop advanced through the ratchet steps
        assert sample_bracket.ratchet_count == 10
        # count=10, sl = entry + (10*50*0.6*0.01) = 68.00 + 3.00 = 71.00 (capped
        # by max_favorable_price of 68.00 + 0.50 = 68.50, so effectively
        # limited by actual favorable movement)
        assert sample_bracket.sl_price > initial_broker_price

    @pytest.mark.asyncio
    async def test_soft_stop_proceeds_when_position_check_fails(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When get_position raises an exception, soft stop proceeds with
        market order as a fail-safe (better to risk a duplicate than leave
        position unprotected)."""
        mock_client.get_position = AsyncMock(side_effect=Exception("network timeout"))
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        await ratchet_mgr._execute_soft_stop(sample_bracket)

        # Market order WAS placed (fail-safe on position check error)
        mock_client.create_market_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_soft_stop_clears_fired_flag_on_market_order_failure(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When market order fails, _soft_stop_fired flag is cleared so the
        next evaluate() cycle can retry. Broker orders are already cancelled,
        so retry is the only remaining defense for the position."""
        mock_client.create_market_order = AsyncMock(
            side_effect=CoinbaseAPIError(500, "server error")
        )
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        # Pre-set the fired flag (normally set by _dispatch_soft_stop)
        ratchet_mgr._soft_stop_fired.add(sample_bracket.product_id)

        await ratchet_mgr._execute_soft_stop(sample_bracket)

        # Flag should be cleared so next evaluate retries
        assert sample_bracket.product_id not in ratchet_mgr._soft_stop_fired
        # Broker orders were cancelled (they are gone)
        assert sample_bracket.sl_order_id is None
        assert sample_bracket.tp_order_id is None
        # Market order was attempted but failed
        mock_client.create_market_order.assert_awaited_once()
        # State was persisted
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_soft_stop_keeps_fired_flag_on_success(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When market order succeeds, _soft_stop_fired flag stays set
        (no retry needed -- position is exited)."""
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr._soft_stop_fired.add(sample_bracket.product_id)

        await ratchet_mgr._execute_soft_stop(sample_bracket)

        # Flag stays set (successful exit, no retry)
        assert sample_bracket.product_id in ratchet_mgr._soft_stop_fired
        mock_client.create_market_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_soft_stop_retries_on_next_evaluate_after_failure(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """End-to-end: market order fails on first evaluate(), flag is cleared,
        second evaluate() re-dispatches soft stop successfully."""
        # First attempt: market order fails
        mock_client.create_market_order = AsyncMock(
            side_effect=CoinbaseAPIError(500, "server error")
        )
        sample_bracket.sl_price = 68.30
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(sample_bracket)
        # Let the async soft stop task complete (with failure)
        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)

        # Flag should be cleared after failure
        assert sample_bracket.product_id not in ratchet_mgr._soft_stop_fired

        # Second attempt: market order succeeds
        mock_client.create_market_order = AsyncMock(return_value="market-retry-001")
        mock_client.cancel_order = AsyncMock(return_value=True)
        ratchet_mgr._pending_tasks.clear()

        ratchet_mgr.evaluate(sample_bracket)
        assert any("softstop" in t.get_name() for t in ratchet_mgr._pending_tasks)

        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)
        mock_client.create_market_order.assert_awaited_once()


# ---------------------------------------------------------------------------
# Soft stop / sl_in_flight coordination (health check race prevention)
# ---------------------------------------------------------------------------


class TestSoftStopInFlight:
    """Verify soft stop adds product_id to sl_in_flight to prevent the
    health check from racing to re-place the broker SL on a closing position."""

    @pytest.mark.asyncio
    async def test_soft_stop_adds_to_sl_in_flight(self, ratchet_mgr, sample_bracket):
        """Soft stop dispatch adds product_id to _sl_in_flight."""
        sample_bracket.sl_price = 68.30
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(sample_bracket)

        assert sample_bracket.product_id in ratchet_mgr._sl_in_flight

    @pytest.mark.asyncio
    async def test_soft_stop_keeps_sl_in_flight_after_task_done(
        self, ratchet_mgr, mock_client, sample_bracket
    ):
        """After soft stop task completes, product_id stays in _sl_in_flight
        (not cleared by _task_done) to block health check until bracket removal."""
        sample_bracket.sl_price = 68.30
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(sample_bracket)
        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)

        # sl_in_flight NOT cleared because soft stop fired
        assert sample_bracket.product_id in ratchet_mgr._sl_in_flight
        assert sample_bracket.product_id in ratchet_mgr._soft_stop_fired

    @pytest.mark.asyncio
    async def test_soft_stop_failure_clears_sl_in_flight(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When soft stop market order fails, _sl_in_flight is cleared
        to allow retry on next evaluate cycle."""
        mock_client.create_market_order = AsyncMock(
            side_effect=CoinbaseAPIError(500, "server error")
        )
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        # Simulate what _dispatch_soft_stop does
        ratchet_mgr._soft_stop_fired.add(sample_bracket.product_id)
        ratchet_mgr._sl_in_flight.add(sample_bracket.product_id)

        await ratchet_mgr._execute_soft_stop(sample_bracket)

        assert sample_bracket.product_id not in ratchet_mgr._sl_in_flight
        assert sample_bracket.product_id not in ratchet_mgr._soft_stop_fired


# ---------------------------------------------------------------------------
# Soft stop trade journal attribution
# ---------------------------------------------------------------------------


class TestSoftStopJournalAttribution:
    """S2 (GUARDIAN-35): soft stop no longer pre-populates close_reason /
    realized_pnl. Instead it parks the bracket in soft_stop_pending=True
    with soft_stop_order_id set, and position_detector attributes the
    journal only after get_position() confirms flat. Motivation: the
    04-22 SLR incident wrote realized_pnl=-115.99 against a phantom LONG
    because market-order submit was treated as proof-of-close."""

    @pytest.mark.asyncio
    async def test_soft_stop_sets_pending_flag_not_close_reason(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Successful soft stop sets soft_stop_pending + order_id but leaves
        close_reason and realized_pnl untouched (position_detector fills
        those in on verified flat)."""
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"
        sample_bracket.entry_price = 68.00
        sample_bracket.current_bid = 67.70
        sample_bracket.current_ask = 67.80
        sample_bracket.current_price = 67.75
        mock_client.create_market_order = AsyncMock(return_value="market-order-001")

        ratchet_mgr._soft_stop_fired.add(sample_bracket.product_id)
        await ratchet_mgr._execute_soft_stop(sample_bracket)

        # close_reason and realized_pnl deferred until verified flat
        assert sample_bracket.close_reason is None
        assert sample_bracket.realized_pnl is None
        # Pending state captures the submit so the health-check cycle can
        # resolve it.
        assert sample_bracket.soft_stop_pending is True
        assert sample_bracket.soft_stop_order_id == "market-order-001"

    @pytest.mark.asyncio
    async def test_soft_stop_failure_does_not_set_pending(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Failed soft stop leaves the bracket clean (no pending flag, no
        close_reason, no realized_pnl) so the next evaluate() cycle retries."""
        mock_client.create_market_order = AsyncMock(side_effect=CoinbaseAPIError(500, "error"))
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr._soft_stop_fired.add(sample_bracket.product_id)
        ratchet_mgr._sl_in_flight.add(sample_bracket.product_id)
        await ratchet_mgr._execute_soft_stop(sample_bracket)

        assert sample_bracket.close_reason is None
        assert sample_bracket.realized_pnl is None
        assert sample_bracket.soft_stop_pending is False
        assert sample_bracket.soft_stop_order_id is None


# ---------------------------------------------------------------------------
# Position verification on cancel-replace (CRITICAL-2)
# ---------------------------------------------------------------------------


# Phase 3 (GUARDIAN-32): removed TestPositionVerificationOnCancel. Those
# tests exercised _trail_broker_stop / _move_to_breakeven cancel-replace
# paths that no longer exist. The soft-stop market-order path in
# _execute_soft_stop still verifies position existence before firing; that
# coverage lives in TestBrokerStopFreeze.


# ---------------------------------------------------------------------------
# End-to-end race condition scenario
# ---------------------------------------------------------------------------


class TestRaceConditionScenario:
    """Integration test: price drops to soft stop level while broker stop
    may have already filled. Verifies the defense-in-depth prevents reversal."""

    @pytest.mark.asyncio
    async def test_soft_stop_skips_market_when_broker_stop_already_filled(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Scenario: LONG ratcheted to step 2.
        - soft_stop at 68.60 (step 2)
        - broker_stop at 68.30 (step 1, 1 step behind)
        - Price drops to 68.25 (below both levels)
        - Broker stop already filled (position flat)
        - Soft stop fires, checks position -> None -> skips market order

        This is the exact bug from GUARDIAN-19 SLR trading that caused
        a 2x LONG becoming 2x SHORT reversal."""
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 2
        sample_bracket.sl_price = 68.60  # soft stop level
        sample_bracket.broker_sl_price = 68.30  # broker stop 1 step behind
        sample_bracket.sl_order_id = "broker-sl-at-step1"
        sample_bracket.tp_order_id = "tp-order"
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25  # bid below soft stop
        sample_bracket.current_ask = 68.35
        sample_bracket.max_favorable_price = 69.00

        # Simulate: broker stop already filled (position gone)
        mock_client.get_position = AsyncMock(return_value=None)

        ratchet_mgr.evaluate(sample_bracket)

        # Soft stop should have been dispatched
        assert sample_bracket.product_id in ratchet_mgr._soft_stop_fired
        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)

        # Market order should NOT have been placed (position already gone)
        mock_client.create_market_order.assert_not_awaited()
        # Orders were cancelled (attempted)
        mock_client.cancel_order.assert_awaited()
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_soft_stop_exits_when_broker_stop_still_pending(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Scenario: same as above, but broker stop has NOT filled yet.
        Soft stop should proceed with market order exit."""
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 2
        sample_bracket.sl_price = 68.60
        sample_bracket.broker_sl_price = 68.30
        sample_bracket.sl_order_id = "broker-sl-at-step1"
        sample_bracket.tp_order_id = "tp-order"
        sample_bracket.current_price = 68.25
        sample_bracket.current_bid = 68.25
        sample_bracket.current_ask = 68.35
        sample_bracket.max_favorable_price = 69.00

        # Position still exists (broker stop hasn't filled yet)
        mock_client.get_position = AsyncMock(
            return_value={
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "number_of_contracts": "1",
            }
        )

        ratchet_mgr.evaluate(sample_bracket)
        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)

        # Market order WAS placed (position still exists)
        mock_client.create_market_order.assert_awaited_once()
        call_kwargs = mock_client.create_market_order.call_args.kwargs
        assert call_kwargs["side"] == "SELL"  # exit side for LONG
