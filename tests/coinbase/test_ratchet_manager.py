"""Tests for the RatchetManager -- ratchet exit logic for Coinbase FCM futures.

Covers MFE/MAE tracking, breakeven logic, ratchet steps, TP extension,
evaluate dispatch, async order operations, and task lifecycle.
"""

import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.models import RatchetBracket, round_to_tick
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
    client.get_position = AsyncMock(return_value={
        "product_id": "CL-28MAR26-CDE",
        "side": "LONG",
        "number_of_contracts": "1",
    })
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

class TestTPExtension:
    """Take-profit extension logic."""

    def test_should_extend_tp_when_close(self, ratchet_mgr, sample_bracket):
        """Price within 2 * ratchet_step * tick of TP triggers extension."""
        # tp_price=69.50, proximity = 2*50*0.01 = 1.0
        # triggers when current_price >= 69.50 - 1.0 = 68.50
        sample_bracket.current_price = 68.60
        result = ratchet_mgr._should_extend_tp(sample_bracket)
        assert result is True

    def test_should_not_extend_tp_when_far(self, ratchet_mgr, sample_bracket):
        """Price far from TP does NOT trigger extension."""
        sample_bracket.current_price = 68.20  # far below 68.50 threshold
        result = ratchet_mgr._should_extend_tp(sample_bracket)
        assert result is False

    def test_tp_extension_disabled(self, ratchet_mgr, sample_bracket):
        """extend_tp=False prevents extension regardless of proximity."""
        sample_bracket.extend_tp = False
        sample_bracket.current_price = 69.45  # very close to TP
        result = ratchet_mgr._should_extend_tp(sample_bracket)
        assert result is False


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
        sample_bracket.extend_tp = False  # isolate SL test
        ratchet_mgr.evaluate(sample_bracket)
        assert len(ratchet_mgr._pending_tasks) == 0

    def test_evaluate_skips_tp_when_tp_in_flight(self, ratchet_mgr, sample_bracket):
        """product_id in _tp_in_flight -> no TP action dispatched."""
        ratchet_mgr._tp_in_flight.add(sample_bracket.product_id)
        # Price close to TP to trigger extension
        sample_bracket.current_price = 69.00
        sample_bracket.max_favorable_price = 69.00
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 10  # max ratchets reached, no SL action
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
        sample_bracket.extend_tp = False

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

    @pytest.mark.asyncio
    async def test_evaluate_dispatches_ratchet_and_tp_concurrently(
        self, ratchet_mgr, mock_tracker, sample_bracket
    ):
        """Ratchet + TP extension dispatch concurrently.

        At ratchet step 2+, broker stop trails (async) alongside TP
        extension (async). Soft stop always updates synchronously.
        """
        # Set up: breakeven already hit, enough MFE for 2 ratchet steps,
        # and price close to TP to trigger extension.
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 0
        sample_bracket.broker_sl_price = 68.05  # at breakeven
        # ratchet_step=50, tick=0.01 -> need 50+ ticks MFE
        # TP proximity = 2*50*0.01 = 1.0 -> within 1.0 of TP (69.50)
        sample_bracket.current_price = 69.00
        sample_bracket.max_favorable_price = 69.00  # 100 ticks MFE -> 2 steps
        sample_bracket.sl_order_id = "old-sl"
        sample_bracket.tp_order_id = "old-tp"

        ratchet_mgr.evaluate(sample_bracket)

        # Both broker stop trail and TP extension create async tasks
        assert len(ratchet_mgr._pending_tasks) == 2
        assert sample_bracket.product_id in ratchet_mgr._sl_in_flight
        assert sample_bracket.product_id in ratchet_mgr._tp_in_flight

        task_names = {t.get_name() for t in ratchet_mgr._pending_tasks}
        assert any(name.startswith("tp-") for name in task_names)
        assert any(name.startswith("sl-") for name in task_names)

        # Soft stop already updated synchronously
        # count=2 (100 ticks / 50 step), sl = entry + (2*50*0.6*0.01) = 68.60
        assert sample_bracket.ratchet_count == 2
        assert sample_bracket.sl_price == pytest.approx(68.60)
        # Note: persist is NOT called in _dispatch_ratchet (event loop does it
        # after evaluate() returns). Async tasks persist after completion.

        # Let tasks complete
        await asyncio.gather(*ratchet_mgr._pending_tasks)
        await asyncio.sleep(0)

        # Verify async tasks actually updated state:
        # Broker stop trailed to step 1: 68.00 + (1*50*0.6*0.01) = 68.30
        assert sample_bracket.broker_sl_price == pytest.approx(68.30)
        assert sample_bracket.sl_order_id == "new-order-123"
        # TP was extended
        assert sample_bracket.tp_order_id == "new-tp-456"

    @pytest.mark.asyncio
    async def test_evaluate_dispatches_breakeven(self, ratchet_mgr, sample_bracket):
        """Full flow: price above threshold -> breakeven task created."""
        sample_bracket.current_price = 68.55
        sample_bracket.max_favorable_price = 68.55
        sample_bracket.breakeven_hit = False
        sample_bracket.sl_order_id = "old-sl-order"
        sample_bracket.extend_tp = False  # isolate SL test

        ratchet_mgr.evaluate(sample_bracket)
        assert len(ratchet_mgr._pending_tasks) == 1
        assert sample_bracket.product_id in ratchet_mgr._sl_in_flight

        # Let the async task complete
        await asyncio.gather(*ratchet_mgr._pending_tasks)

        # Breakeven should now be hit
        assert sample_bracket.breakeven_hit is True
        # SL price should be at breakeven: 68.05
        assert sample_bracket.sl_price == pytest.approx(68.05)


# ---------------------------------------------------------------------------
# Async operations
# ---------------------------------------------------------------------------

class TestAsyncOperations:
    """Tests for async order cancel/place/edit operations."""

    @pytest.mark.asyncio
    async def test_move_to_breakeven_cancel_and_place(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Happy path: cancel old SL, place new SL at breakeven."""
        sample_bracket.sl_order_id = "old-sl-123"
        new_sl = 68.05

        await ratchet_mgr._move_to_breakeven(sample_bracket, new_sl)

        mock_client.cancel_order.assert_awaited_once_with("old-sl-123")
        mock_client.create_stop_limit_order.assert_awaited_once()
        call_kwargs = mock_client.create_stop_limit_order.call_args.kwargs
        assert call_kwargs["product_id"] == "CL-28MAR26-CDE"
        assert call_kwargs["side"] == "SELL"  # exit side for LONG
        assert call_kwargs["stop_price"] == str(new_sl)

        assert sample_bracket.sl_order_id == "new-order-123"
        assert sample_bracket.sl_price == new_sl
        assert sample_bracket.broker_sl_price == new_sl
        assert sample_bracket.breakeven_hit is True
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_move_to_breakeven_cancel_fails_aborts(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Cancel failure -> keep current SL, do not place new order."""
        sample_bracket.sl_order_id = "old-sl-123"
        sample_bracket.sl_price = 67.20
        mock_client.cancel_order = AsyncMock(
            side_effect=CoinbaseAPIError(500, "server error")
        )

        await ratchet_mgr._move_to_breakeven(sample_bracket, 68.05)

        # Cancel was attempted
        mock_client.cancel_order.assert_awaited_once()
        # Place was NOT called (cancel failed)
        mock_client.create_stop_limit_order.assert_not_awaited()
        # Original SL preserved
        assert sample_bracket.sl_order_id == "old-sl-123"
        assert sample_bracket.sl_price == 67.20
        assert sample_bracket.breakeven_hit is False

    @pytest.mark.asyncio
    async def test_trail_broker_stop_happy_path(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Cancel old broker stop and place new one at trailing level."""
        sample_bracket.sl_order_id = "old-broker-sl"
        sample_bracket.broker_sl_price = 68.05
        new_broker_sl = 68.30

        await ratchet_mgr._trail_broker_stop(sample_bracket, new_broker_sl)

        mock_client.cancel_order.assert_awaited_once_with("old-broker-sl")
        mock_client.create_stop_limit_order.assert_awaited_once()
        call_kwargs = mock_client.create_stop_limit_order.call_args.kwargs
        assert call_kwargs["stop_price"] == str(new_broker_sl)
        assert sample_bracket.sl_order_id == "new-order-123"
        assert sample_bracket.broker_sl_price == pytest.approx(68.30)
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_trail_broker_stop_cancel_fails_keeps_current(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Cancel failure keeps broker stop at current level."""
        sample_bracket.sl_order_id = "old-broker-sl"
        sample_bracket.broker_sl_price = 68.05
        mock_client.cancel_order = AsyncMock(
            side_effect=CoinbaseAPIError(500, "server error")
        )

        await ratchet_mgr._trail_broker_stop(sample_bracket, 68.30)

        mock_client.cancel_order.assert_awaited_once()
        mock_client.create_stop_limit_order.assert_not_awaited()
        assert sample_bracket.sl_order_id == "old-broker-sl"
        assert sample_bracket.broker_sl_price == pytest.approx(68.05)

    @pytest.mark.asyncio
    async def test_extend_take_profit_cancel_replace(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """TP extension cancels old TP and places new limit order."""
        sample_bracket.tp_order_id = "old-tp-789"
        mock_client.create_limit_order = AsyncMock(return_value="new-tp-456")
        new_tp = 70.00

        await ratchet_mgr._extend_take_profit(sample_bracket, new_tp)

        mock_client.cancel_order.assert_awaited_once_with("old-tp-789")
        mock_client.create_limit_order.assert_awaited_once_with(
            product_id=sample_bracket.product_id,
            side="SELL",
            size=str(sample_bracket.quantity),
            price=str(new_tp),
        )
        assert sample_bracket.tp_order_id == "new-tp-456"
        assert sample_bracket.tp_price == new_tp
        mock_tracker.persist.assert_called()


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

        task = asyncio.create_task(
            noop(), name=f"sl-breakeven-{product_id}"
        )
        ratchet_mgr._pending_tasks.add(task)
        task.add_done_callback(ratchet_mgr._task_done)

        await task
        await asyncio.sleep(0)

        assert product_id not in ratchet_mgr._sl_in_flight
        assert task not in ratchet_mgr._pending_tasks

    @pytest.mark.asyncio
    async def test_task_done_clears_tp_in_flight(self, ratchet_mgr, sample_bracket):
        """TP task completion clears product_id from _tp_in_flight."""
        product_id = sample_bracket.product_id
        ratchet_mgr._tp_in_flight.add(product_id)

        async def noop():
            pass

        task = asyncio.create_task(
            noop(), name=f"tp-extend-{product_id}"
        )
        ratchet_mgr._pending_tasks.add(task)
        task.add_done_callback(ratchet_mgr._task_done)

        await task
        await asyncio.sleep(0)

        assert product_id not in ratchet_mgr._tp_in_flight
        assert task not in ratchet_mgr._pending_tasks


# ---------------------------------------------------------------------------
# Broker stop freeze + soft stop defense-in-depth tests
# ---------------------------------------------------------------------------

class TestBrokerStopFreeze:
    """Tests for the broker stop freeze and soft stop position-check safety."""

    def test_ratchet_step_1_no_broker_trail(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Ratchet step 1 updates soft stop only -- broker stop stays at
        breakeven. Broker trail only starts at step 2+."""
        sample_bracket.breakeven_hit = True
        sample_bracket.sl_order_id = "broker-sl-at-breakeven"
        sample_bracket.broker_sl_price = 68.05
        sample_bracket.sl_price = 68.05
        sample_bracket.ratchet_count = 0
        # 60 ticks MFE -> 1 ratchet step (need 50+ for step 1)
        sample_bracket.current_price = 68.60
        sample_bracket.max_favorable_price = 68.60
        sample_bracket.extend_tp = False

        ratchet_mgr.evaluate(sample_bracket)

        # Broker orders NOT touched (step 1 stays at breakeven)
        mock_client.cancel_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()
        assert sample_bracket.sl_order_id == "broker-sl-at-breakeven"
        # Soft stop advanced to ratchet 1 level
        # 1 * 50 * 0.6 * 0.01 = 0.30, entry 68.00 + 0.30 = 68.30
        assert sample_bracket.sl_price == pytest.approx(68.30)
        assert sample_bracket.ratchet_count == 1
        assert sample_bracket.broker_sl_price == pytest.approx(68.05)

    @pytest.mark.asyncio
    async def test_breakeven_sets_broker_sl_price(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """After breakeven, bracket.broker_sl_price equals the breakeven price."""
        sample_bracket.sl_order_id = "old-sl"
        assert sample_bracket.broker_sl_price is None

        be_price = ratchet_mgr._breakeven_price(sample_bracket)
        await ratchet_mgr._move_to_breakeven(sample_bracket, be_price)

        assert sample_bracket.broker_sl_price == pytest.approx(68.05)
        assert sample_bracket.sl_price == pytest.approx(68.05)
        assert sample_bracket.breakeven_hit is True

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
        mock_client.get_position = AsyncMock(return_value={
            "product_id": "CL-28MAR26-CDE",
            "side": "LONG",
            "number_of_contracts": "1",
        })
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

    @pytest.mark.asyncio
    async def test_ratchet_step_2_trails_broker_stop(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """At ratchet step 2+, broker stop trails to step N-1 level.

        Soft stop updates synchronously to step 2 (68.60).
        Broker stop dispatches async move from breakeven (68.05) to
        step 1 level (68.30). This maintains a 1-step gap.
        """
        sample_bracket.breakeven_hit = True
        sample_bracket.ratchet_count = 0
        sample_bracket.sl_order_id = "broker-sl-at-breakeven"
        sample_bracket.broker_sl_price = 68.05
        sample_bracket.sl_price = 68.05
        # 100 ticks MFE -> 2 ratchet steps expected
        sample_bracket.current_price = 69.00
        sample_bracket.max_favorable_price = 69.00
        sample_bracket.extend_tp = False

        ratchet_mgr.evaluate(sample_bracket)

        # Soft stop updated synchronously
        assert sample_bracket.ratchet_count == 2
        assert sample_bracket.sl_price == pytest.approx(68.60)
        # Broker stop trail dispatched as async task
        assert len(ratchet_mgr._pending_tasks) == 1
        assert sample_bracket.product_id in ratchet_mgr._sl_in_flight
        task_names = {t.get_name() for t in ratchet_mgr._pending_tasks}
        assert any("sl-ratchet" in name for name in task_names)

        # Let async task complete
        await asyncio.gather(*ratchet_mgr._pending_tasks)
        await asyncio.sleep(0)

        # Broker stop moved to step 1 level: 68.00 + (1*50*0.6*0.01) = 68.30
        assert sample_bracket.broker_sl_price == pytest.approx(68.30)
        mock_client.cancel_order.assert_awaited_once_with("broker-sl-at-breakeven")
        mock_client.create_stop_limit_order.assert_awaited_once()
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_soft_stop_proceeds_when_position_check_fails(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """When get_position raises an exception, soft stop proceeds with
        market order as a fail-safe (better to risk a duplicate than leave
        position unprotected)."""
        mock_client.get_position = AsyncMock(
            side_effect=Exception("network timeout")
        )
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
# Position verification on cancel-replace (CRITICAL-2)
# ---------------------------------------------------------------------------

class TestPositionVerificationOnCancel:
    """After _cancel_order_safe returns True (which covers both 'cancelled'
    and 'already filled'), verify the position still exists before placing
    a new order. Prevents orphaned orders on flat positions."""

    @pytest.mark.asyncio
    async def test_trail_broker_stop_aborts_when_position_gone(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """If SL was filled (not cancelled), get_position returns None.
        _trail_broker_stop should abort without placing a new stop order."""
        sample_bracket.sl_order_id = "filled-sl-order"
        sample_bracket.broker_sl_price = 68.05
        mock_client.get_position = AsyncMock(return_value=None)

        await ratchet_mgr._trail_broker_stop(sample_bracket, 68.30)

        # Cancel was called
        mock_client.cancel_order.assert_awaited_once_with("filled-sl-order")
        # Position check returned None -> no new stop placed
        mock_client.create_stop_limit_order.assert_not_awaited()
        # sl_order_id cleared
        assert sample_bracket.sl_order_id is None
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_trail_broker_stop_proceeds_when_position_exists(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Happy path: position still exists after cancel, new stop placed."""
        sample_bracket.sl_order_id = "old-sl-order"
        sample_bracket.broker_sl_price = 68.05
        mock_client.get_position = AsyncMock(return_value={
            "product_id": "CL-28MAR26-CDE",
        })

        await ratchet_mgr._trail_broker_stop(sample_bracket, 68.30)

        mock_client.cancel_order.assert_awaited_once()
        mock_client.get_position.assert_awaited_once_with("CL-28MAR26-CDE")
        mock_client.create_stop_limit_order.assert_awaited_once()
        assert sample_bracket.broker_sl_price == pytest.approx(68.30)

    @pytest.mark.asyncio
    async def test_trail_broker_stop_proceeds_on_position_check_failure(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """If get_position raises, proceed as fail-safe (better to have a
        stop than leave position unprotected during a network blip)."""
        sample_bracket.sl_order_id = "old-sl-order"
        mock_client.get_position = AsyncMock(
            side_effect=Exception("network timeout")
        )

        await ratchet_mgr._trail_broker_stop(sample_bracket, 68.30)

        # Proceeds with placement despite position check failure
        mock_client.create_stop_limit_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_breakeven_aborts_when_position_gone(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """If SL was filled during breakeven move, get_position returns None.
        _move_to_breakeven should abort without placing new stop."""
        sample_bracket.sl_order_id = "filled-sl-order"
        mock_client.get_position = AsyncMock(return_value=None)

        await ratchet_mgr._move_to_breakeven(sample_bracket, 68.05)

        mock_client.cancel_order.assert_awaited_once_with("filled-sl-order")
        mock_client.create_stop_limit_order.assert_not_awaited()
        assert sample_bracket.sl_order_id is None
        assert sample_bracket.breakeven_hit is False
        mock_tracker.persist.assert_called()

    @pytest.mark.asyncio
    async def test_breakeven_proceeds_when_position_exists(
        self, ratchet_mgr, mock_client, mock_tracker, sample_bracket
    ):
        """Happy path: position still exists after cancel, breakeven placed."""
        sample_bracket.sl_order_id = "old-sl-order"
        mock_client.get_position = AsyncMock(return_value={
            "product_id": "CL-28MAR26-CDE",
        })

        await ratchet_mgr._move_to_breakeven(sample_bracket, 68.05)

        mock_client.cancel_order.assert_awaited_once()
        mock_client.get_position.assert_awaited_once_with("CL-28MAR26-CDE")
        mock_client.create_stop_limit_order.assert_awaited_once()
        assert sample_bracket.breakeven_hit is True
        assert sample_bracket.broker_sl_price == pytest.approx(68.05)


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
        mock_client.get_position = AsyncMock(return_value={
            "product_id": "CL-28MAR26-CDE",
            "side": "LONG",
            "number_of_contracts": "1",
        })

        ratchet_mgr.evaluate(sample_bracket)
        await asyncio.gather(*ratchet_mgr._pending_tasks, return_exceptions=True)
        await asyncio.sleep(0)

        # Market order WAS placed (position still exists)
        mock_client.create_market_order.assert_awaited_once()
        call_kwargs = mock_client.create_market_order.call_args.kwargs
        assert call_kwargs["side"] == "SELL"  # exit side for LONG
