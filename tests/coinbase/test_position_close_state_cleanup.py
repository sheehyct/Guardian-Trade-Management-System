"""Regression tests for two bugs observed live on SLR-28APR26-CDE 2026-04-21.

Bug #1: PositionDetector constructor used ``sl_in_flight or set()`` which
creates a NEW set whenever the input is falsy (an empty set is falsy in
Python). This silently broke the intended sharing with
``RatchetManager.sl_in_flight``, so the detector's health-check skip
guard operated on a permanently empty set -- defeating the whole point of
passing the set in.

Bug #2: After a soft-stop close, ``RatchetManager._soft_stop_fired`` and
``_sl_in_flight`` retained the product_id forever (only cleared on
full ``shutdown()``). A new position adopted with the same product_id
inherited the blocked dispatch state: ``evaluate()``'s breakeven guard
``if product not in _sl_in_flight`` never passed, and breakeven/ratchet
never fired. Observed live: SLR LONG adopted 20:18:05 after a 20:15:04
soft-stop close ran for 3+ hours with +123 ticks of MFE without a single
BREAKEVEN or RATCHET log line while the broker stop stayed at the
original adoption level.

The fix wires ``PositionDetector._close_bracket`` to call
``RatchetManager.on_position_closed(product_id)`` which discards the
product_id from all three per-position sets.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.config import (
    CoinbaseApiConfig,
    CoinbaseGuardianConfig,
    InstrumentConfig,
    RatchetParams,
)
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.ratchet_manager import RatchetManager


# --- Fixtures ---


@pytest.fixture
def slr_instrument() -> InstrumentConfig:
    return InstrumentConfig(
        display_name="Nano Silver",
        tick_size=0.005,
        tick_value=0.25,
        default_tp_ticks=200,
        default_sl_ticks=100,
        ratchet=RatchetParams(
            ratchet_step=60,
            sl_trail_ratio=0.5,
            breakeven_threshold=40,
            breakeven_buffer=24,
            max_ratchets=50,
            sl_slippage_ticks=200,
        ),
    )


@pytest.fixture
def slr_config(tmp_path, slr_instrument) -> CoinbaseGuardianConfig:
    return CoinbaseGuardianConfig(
        api=CoinbaseApiConfig(
            api_key_name="organizations/test-org/apiKeys/test-key",
            api_key_secret="-----BEGIN EC PRIVATE KEY-----\ntest\n-----END EC PRIVATE KEY-----\n",
        ),
        dry_run=True,
        state_file=tmp_path / "state.json",
        trade_journal_path=tmp_path / "journal.jsonl",
        log_dir=tmp_path / "logs",
        health_file=tmp_path / "health.json",
        instruments={"SLR": slr_instrument},
    )


def _slr_bracket() -> RatchetBracket:
    return RatchetBracket(
        product_id="SLR-28APR26-CDE",
        side="LONG",
        entry_price=77.455,
        quantity=2,
        tp_price=78.455,
        tp_order_id="tp-001",
        sl_price=76.955,
        sl_order_id="sl-001",
        status="monitoring",
        ratchet_step=60,
        sl_trail_ratio=0.5,
        breakeven_threshold=40,
        breakeven_buffer=24,
        max_ratchets=50,
        sl_slippage_ticks=200,
        tick_size=0.005,
        tick_value=0.25,
        instrument_name="Nano Silver",
        max_favorable_price=77.455,
        max_adverse_price=77.455,
        current_price=77.455,
    )


# --- Bug #1: set sharing ---


class TestSlInFlightSharing:
    def test_detector_shares_sl_in_flight_with_ratchet_manager(self, tmp_path, slr_config):
        """Detector and ratchet_manager must see the SAME set object.

        Pre-fix (`sl_in_flight or set()`) created a new set when input was
        empty, breaking the share. Mutations via ratchet_manager would not
        be visible to the detector's health-check guard.
        """
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        client = MagicMock()
        mgr = RatchetManager(client=client, tracker=tracker, dry_run=True)
        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=slr_config,
            sl_in_flight=mgr.sl_in_flight,
        )
        # Must be the SAME set object -- identity check, not just equality
        assert detector._sl_in_flight is mgr._sl_in_flight

    def test_detector_gets_fresh_set_when_none_passed(self, tmp_path, slr_config):
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        detector = PositionDetector(
            client=MagicMock(),
            tracker=tracker,
            config=slr_config,
            sl_in_flight=None,
        )
        assert isinstance(detector._sl_in_flight, set)
        assert detector._sl_in_flight == set()

    def test_mutation_propagates_both_directions(self, tmp_path, slr_config):
        """With the shared set, adding from one side is visible to the other."""
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        client = MagicMock()
        mgr = RatchetManager(client=client, tracker=tracker, dry_run=True)
        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=slr_config,
            sl_in_flight=mgr.sl_in_flight,
        )
        # RatchetManager simulates dispatching an SL op
        mgr._sl_in_flight.add("SLR-28APR26-CDE")
        assert "SLR-28APR26-CDE" in detector._sl_in_flight


# --- Bug #2: post-close state cleanup ---


class TestRatchetManagerOnPositionClosed:
    def test_discards_from_all_sets(self, tmp_path):
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        mgr = RatchetManager(client=MagicMock(), tracker=tracker, dry_run=True)
        mgr._sl_in_flight.add("SLR-28APR26-CDE")
        mgr._soft_stop_fired.add("SLR-28APR26-CDE")

        mgr.on_position_closed("SLR-28APR26-CDE")

        assert "SLR-28APR26-CDE" not in mgr._sl_in_flight
        assert "SLR-28APR26-CDE" not in mgr._soft_stop_fired

    def test_discard_unknown_product_is_safe(self, tmp_path):
        """Idempotent -- calling on an unknown product_id must not raise."""
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        mgr = RatchetManager(client=MagicMock(), tracker=tracker, dry_run=True)
        mgr.on_position_closed("NEVER-ADDED")  # should not raise

    def test_leaves_other_products_untouched(self, tmp_path):
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        mgr = RatchetManager(client=MagicMock(), tracker=tracker, dry_run=True)
        mgr._sl_in_flight.update({"SLR-28APR26-CDE", "GOL-27MAY26-CDE"})
        mgr._soft_stop_fired.update({"SLR-28APR26-CDE", "GOL-27MAY26-CDE"})

        mgr.on_position_closed("SLR-28APR26-CDE")

        assert "SLR-28APR26-CDE" not in mgr._sl_in_flight
        assert "GOL-27MAY26-CDE" in mgr._sl_in_flight
        assert "SLR-28APR26-CDE" not in mgr._soft_stop_fired
        assert "GOL-27MAY26-CDE" in mgr._soft_stop_fired


# --- Bug #2 integration: close_bracket invokes callback ---


class TestCloseBracketInvokesCallback:
    @pytest.mark.asyncio
    async def test_close_bracket_calls_on_position_closed_callback(self, tmp_path, slr_config):
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        bracket = _slr_bracket()
        tracker.add_position(bracket)

        client = MagicMock()
        client.cancel_order = AsyncMock(return_value=True)

        seen: list[str] = []

        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=slr_config,
            on_position_closed=seen.append,
        )

        await detector._close_bracket(bracket, "closed_while_offline")

        assert seen == ["SLR-28APR26-CDE"]

    @pytest.mark.asyncio
    async def test_close_bracket_callback_failure_is_non_fatal(self, tmp_path, slr_config):
        """Callback must never break the close flow -- the bracket must still
        be removed from the tracker and journaled even if the callback raises.
        """
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        bracket = _slr_bracket()
        tracker.add_position(bracket)

        client = MagicMock()
        client.cancel_order = AsyncMock(return_value=True)

        def _explode(product_id: str) -> None:
            raise RuntimeError("boom")

        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=slr_config,
            on_position_closed=_explode,
        )

        await detector._close_bracket(bracket, "closed_while_offline")

        assert tracker.get_position("SLR-28APR26-CDE") is None
        assert bracket.status == "closed"


# --- End-to-end integration: replicate the live SLR scenario ---


class TestLiveSLRScenarioRegression:
    """Replicate the 2026-04-21 SLR live bug end-to-end.

    Scenario: a soft stop fires on position #1, position closes, a new
    position #2 is adopted with the same product_id. Without the fix,
    position #2's evaluate() would see SLR stuck in _sl_in_flight and
    silently skip every breakeven dispatch. With the fix, the close
    callback clears the state and position #2's evaluate() reaches
    the breakeven dispatch path.
    """

    @pytest.mark.asyncio
    async def test_soft_stop_close_then_new_adoption_evaluates_cleanly(self, tmp_path, slr_config):
        tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
        client = MagicMock()
        client.cancel_order = AsyncMock(return_value=True)
        client.get_position = AsyncMock(return_value={"product_id": "SLR-28APR26-CDE"})
        client.create_market_order = AsyncMock(return_value="market-001")
        client.create_stop_limit_order = AsyncMock(return_value="sl-new")

        mgr = RatchetManager(client=client, tracker=tracker, dry_run=False)
        detector = PositionDetector(
            client=client,
            tracker=tracker,
            config=slr_config,
            sl_in_flight=mgr.sl_in_flight,
            on_position_closed=mgr.on_position_closed,
        )

        # Simulate position #1 soft-stop execution by directly mutating the
        # sets the way _dispatch_soft_stop would. We then manually run
        # _execute_soft_stop to exercise the success path (market order).
        bracket1 = _slr_bracket()
        bracket1.current_bid = 76.950
        bracket1.current_ask = 76.955
        bracket1.current_price = 76.952
        tracker.add_position(bracket1)

        mgr._sl_in_flight.add("SLR-28APR26-CDE")
        mgr._soft_stop_fired.add("SLR-28APR26-CDE")
        await mgr._execute_soft_stop(bracket1)

        # Soft stop success path does NOT clear these (deliberate -- the
        # cleanup is supposed to happen when the bracket closes).
        assert "SLR-28APR26-CDE" in mgr._soft_stop_fired
        assert "SLR-28APR26-CDE" in mgr._sl_in_flight

        # Now close the bracket via the detector (mirrors
        # _detect_offline_closes / _check_bracket_orders path).
        await detector._close_bracket(bracket1, "soft_stop")

        # Post-fix: callback cleared per-position state.
        assert "SLR-28APR26-CDE" not in mgr._soft_stop_fired
        assert "SLR-28APR26-CDE" not in mgr._sl_in_flight

        # Adopt position #2 with same product_id.
        bracket2 = _slr_bracket()
        bracket2.max_favorable_price = 78.07  # +123 ticks, past breakeven threshold
        bracket2.current_price = 78.025
        bracket2.current_bid = 78.015
        bracket2.current_ask = 78.040
        tracker.add_position(bracket2)

        # evaluate() must now reach breakeven application. Phase 3
        # (GUARDIAN-32) makes breakeven synchronous: sl_price is updated
        # in memory and breakeven_hit is set. No async task is created
        # and _sl_in_flight remains untouched by breakeven.
        assert bracket2.breakeven_hit is False
        mgr.evaluate(bracket2)

        # Breakeven applied synchronously in Phase 3.
        assert bracket2.breakeven_hit is True
        # Soft stop moved to breakeven level (no async task created).
        assert bracket2.sl_price is not None
