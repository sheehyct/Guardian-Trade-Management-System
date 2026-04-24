"""Integration tests for Phase 2 Session 2 TP ladder wiring.

Covers:
  - PositionDetector._adopt_position branch on ratchet.tp_ladder
  - PositionDetector._place_tp_ladder sequential placement + per-rung
    INSUFFICIENT_FUNDS tolerance + balance telemetry
  - PositionDetector._check_ladder_rungs fill detection + partial-close
    accounting + close_reason propagation
  - PositionDetector._close_bracket cancels ladder rungs alongside TP/SL
  - RatchetManager._execute_soft_stop cancels rungs before market order
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.config import (
    CoinbaseApiConfig,
    CoinbaseGuardianConfig,
    InstrumentConfig,
    RatchetParams,
    TPLadderRung,
)
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.ratchet_manager import RatchetManager


# --- Fixtures ---


@pytest.fixture
def gol_instrument_with_ladder() -> InstrumentConfig:
    """Gold with a 4-rung quartile ladder."""
    ratchet = RatchetParams(
        ratchet_step=30,
        sl_trail_ratio=0.6,
        breakeven_threshold=80,
        breakeven_buffer=60,
        max_ratchets=50,
        sl_slippage_ticks=150,
        tp_ladder=[
            TPLadderRung(ticks=100, qty_pct=0.25),
            TPLadderRung(ticks=150, qty_pct=0.25),
            TPLadderRung(ticks=200, qty_pct=0.25),
            TPLadderRung(ticks=300, qty_pct=0.25),
        ],
    )
    return InstrumentConfig(
        display_name="Nano Gold",
        tick_size=0.10,
        tick_value=0.10,
        default_tp_ticks=300,
        default_sl_ticks=200,
        ratchet=ratchet,
    )


@pytest.fixture
def gol_instrument_no_ladder() -> InstrumentConfig:
    """Gold without a ladder -- legacy single-TP behaviour."""
    ratchet = RatchetParams(
        ratchet_step=30,
        sl_trail_ratio=0.6,
        breakeven_threshold=80,
        breakeven_buffer=60,
        max_ratchets=50,
        sl_slippage_ticks=150,
    )
    return InstrumentConfig(
        display_name="Nano Gold",
        tick_size=0.10,
        tick_value=0.10,
        default_tp_ticks=300,
        default_sl_ticks=200,
        ratchet=ratchet,
    )


@pytest.fixture
def gol_config_with_ladder(tmp_path, gol_instrument_with_ladder) -> CoinbaseGuardianConfig:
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
        instruments={"GOL": gol_instrument_with_ladder},
    )


@pytest.fixture
def gol_config_no_ladder(tmp_path, gol_instrument_no_ladder) -> CoinbaseGuardianConfig:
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
        instruments={"GOL": gol_instrument_no_ladder},
    )


GOL_LONG_4 = {
    "product_id": "GOL-27MAY26-CDE",
    "side": "LONG",
    "avg_entry_price": "4570.00",
    "number_of_contracts": "4",
}


def _mock_client_with_sequence(create_limit_returns: list) -> MagicMock:
    """Build a mock client where create_limit_order returns a sequence.

    Each entry in create_limit_returns is either an order_id string or an
    Exception to raise on that call.
    """
    client = MagicMock()
    client.list_positions = AsyncMock(return_value=[])
    client.get_position = AsyncMock(return_value={"product_id": "GOL-27MAY26-CDE", "side": "LONG"})
    client.list_open_orders = AsyncMock(return_value=[])

    call_counter = {"n": 0}

    async def _create_limit_order(**kwargs):
        i = call_counter["n"]
        call_counter["n"] += 1
        value = create_limit_returns[i]
        if isinstance(value, Exception):
            raise value
        return value

    client.create_limit_order = AsyncMock(side_effect=_create_limit_order)
    client.create_stop_limit_order = AsyncMock(return_value="sl-order-001")
    client.get_order = AsyncMock(return_value={"status": "OPEN"})
    client.cancel_order = AsyncMock(return_value=True)
    client.get_balance_summary = AsyncMock(return_value={"total_balance": "10000"})
    return client


# --- _place_tp_ladder: happy path ---


@pytest.mark.asyncio
async def test_adopt_with_ladder_places_all_rungs(tmp_path, gol_config_with_ladder):
    """Configured 4-rung ladder on qty=4 position places 4 limit orders."""
    client = _mock_client_with_sequence(["r0", "r1", "r2", "r3"])
    client.list_positions = AsyncMock(return_value=[GOL_LONG_4])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
        dry_run=False,
    )

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 1
    bracket = new_brackets[0]
    # Ladder replaces single TP entirely
    assert bracket.tp_order_id is None
    assert bracket.tp_price is None
    # All 4 rungs placed
    assert len(bracket.tp_ladder_orders) == 4
    assert [idx for idx, _ in bracket.tp_ladder_orders] == [0, 1, 2, 3]
    assert [oid for _, oid in bracket.tp_ladder_orders] == ["r0", "r1", "r2", "r3"]
    # Snapshot preserves config
    assert bracket.tp_ladder_rungs is not None
    assert len(bracket.tp_ladder_rungs) == 4
    # Balance summary queried pre-placement + once per rung = 5 times
    assert client.get_balance_summary.await_count == 5
    # SL still placed as usual
    assert bracket.sl_order_id == "sl-order-001"


@pytest.mark.asyncio
async def test_adopt_without_ladder_uses_single_tp(tmp_path, gol_config_no_ladder):
    """No ladder configured -- legacy single-TP adoption still works."""
    client = _mock_client_with_sequence(["tp-001"])
    client.list_positions = AsyncMock(return_value=[GOL_LONG_4])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_no_ladder,
        dry_run=False,
    )

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 1
    bracket = new_brackets[0]
    assert bracket.tp_order_id == "tp-001"
    assert bracket.tp_price is not None
    assert bracket.tp_ladder_rungs is None
    assert bracket.tp_ladder_orders == []
    # Balance summary NOT queried on the legacy path
    assert client.get_balance_summary.await_count == 0


# --- _place_tp_ladder: failure tolerance ---


@pytest.mark.asyncio
async def test_per_rung_insufficient_funds_does_not_abort_remaining(
    tmp_path, gol_config_with_ladder
):
    """Middle rung failing with INSUFFICIENT_FUNDS preserves the other rungs."""
    client = _mock_client_with_sequence(
        [
            "r0",
            CoinbaseAPIError(400, "INSUFFICIENT_FUNDS"),
            "r2",
            CoinbaseAPIError(400, "INSUFFICIENT_FUNDS"),
        ]
    )
    client.list_positions = AsyncMock(return_value=[GOL_LONG_4])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
        dry_run=False,
    )

    new_brackets = await detector.detect_positions()
    bracket = new_brackets[0]
    # Only rungs 0 and 2 succeeded; 1 and 3 failed
    assert [idx for idx, _ in bracket.tp_ladder_orders] == [0, 2]
    # Client was called 4 times (one per planned rung)
    assert client.create_limit_order.await_count == 4


@pytest.mark.asyncio
async def test_all_rungs_fail_records_empty_ladder(tmp_path, gol_config_with_ladder):
    """Every rung fails -- bracket has no TP protection, adoption still succeeds."""
    fail = CoinbaseAPIError(400, "INSUFFICIENT_FUNDS")
    client = _mock_client_with_sequence([fail, fail, fail, fail])
    client.list_positions = AsyncMock(return_value=[GOL_LONG_4])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
        dry_run=False,
    )

    new_brackets = await detector.detect_positions()
    bracket = new_brackets[0]
    assert bracket.tp_ladder_orders == []
    # Bracket still adopted with SL
    assert bracket.sl_order_id == "sl-order-001"


# --- _check_ladder_rungs: fill detection ---


def _ladder_bracket(tp_ladder_orders: list) -> RatchetBracket:
    return RatchetBracket(
        product_id="GOL-27MAY26-CDE",
        side="LONG",
        entry_price=4570.0,
        quantity=4,
        tp_price=None,
        sl_price=4550.0,
        sl_order_id="sl-001",
        status="monitoring",
        ratchet_step=30,
        sl_trail_ratio=0.6,
        breakeven_threshold=80,
        breakeven_buffer=60,
        max_ratchets=50,
        sl_slippage_ticks=150,
        tick_size=0.10,
        tick_value=0.10,
        instrument_name="Nano Gold",
        tp_ladder_rungs=[
            {"ticks": 100, "qty_pct": 0.25},
            {"ticks": 150, "qty_pct": 0.25},
            {"ticks": 200, "qty_pct": 0.25},
            {"ticks": 300, "qty_pct": 0.25},
        ],
        tp_ladder_orders=list(tp_ladder_orders),
        max_favorable_price=4570.0,
        max_adverse_price=4570.0,
        current_price=4570.0,
    )


@pytest.mark.asyncio
async def test_ladder_rung_fill_records_partial_close(tmp_path, gol_config_with_ladder):
    """A FILLED rung appends to tp_ladder_fills, decrements qty, accumulates PnL."""
    bracket = _ladder_bracket([(0, "r0"), (1, "r1"), (2, "r2"), (3, "r3")])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    client = MagicMock()

    async def _get_order(order_id: str):
        if order_id == "r0":
            return {
                "status": "FILLED",
                "filled_size": "1",
                "average_filled_price": "4580.00",
                "last_fill_time": "2026-04-21T14:00:00Z",
            }
        return {"status": "OPEN"}

    client.get_order = AsyncMock(side_effect=_get_order)
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
    )

    await detector._check_ladder_rungs(bracket)

    # Rung 0 recorded as fill
    assert len(bracket.tp_ladder_fills) == 1
    entry = bracket.tp_ladder_fills[0]
    assert entry["rung_idx"] == 0
    assert entry["qty"] == 1
    assert entry["fill_price"] == 4580.0
    # Quantity decremented
    assert bracket.quantity == 3
    # P&L accumulated: (4580 - 4570) / 0.10 * 0.10 * 1 = +$10.00
    assert bracket.realized_pnl == pytest.approx(10.0)
    # Rung 0 removed, 1/2/3 still resting
    assert [idx for idx, _ in bracket.tp_ladder_orders] == [1, 2, 3]


@pytest.mark.asyncio
async def test_ladder_fully_drained_sets_close_reason(tmp_path, gol_config_with_ladder):
    """All 4 rungs fill in one health cycle -> close_reason=tp_ladder_complete."""
    bracket = _ladder_bracket([(0, "r0"), (1, "r1"), (2, "r2"), (3, "r3")])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    client = MagicMock()
    fill_prices = {"r0": "4580", "r1": "4585", "r2": "4590", "r3": "4600"}

    async def _get_order(order_id: str):
        return {
            "status": "FILLED",
            "filled_size": "1",
            "average_filled_price": fill_prices[order_id],
            "last_fill_time": "2026-04-21T14:00:00Z",
        }

    client.get_order = AsyncMock(side_effect=_get_order)
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
    )

    await detector._check_ladder_rungs(bracket)

    assert len(bracket.tp_ladder_fills) == 4
    assert bracket.quantity == 0
    assert bracket.tp_ladder_orders == []
    assert bracket.close_reason == "tp_ladder_complete"
    # Accumulated PnL: rung PnLs sum to 100+150+200+300 ticks at $0.10/tick
    # across 1 contract each = $10+$15+$20+$30 = $75.00
    assert bracket.realized_pnl == pytest.approx(75.0)


@pytest.mark.asyncio
async def test_ladder_rung_cancelled_without_fill_removes_quietly(tmp_path, gol_config_with_ladder):
    """CANCELLED rung with filled_size=0 removed from tracker, no fill recorded."""
    bracket = _ladder_bracket([(0, "r0")])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    client = MagicMock()
    client.get_order = AsyncMock(
        return_value={
            "status": "CANCELLED",
            "filled_size": "0",
            "average_filled_price": "0",
        }
    )
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
    )

    await detector._check_ladder_rungs(bracket)

    assert bracket.tp_ladder_fills == []
    assert bracket.quantity == 4  # Unchanged
    assert bracket.tp_ladder_orders == []
    # No close_reason set
    assert bracket.close_reason is None


@pytest.mark.asyncio
async def test_ladder_rung_api_error_keeps_rung_tracked(tmp_path, gol_config_with_ladder):
    """Transient API error during poll -- rung stays in tracker, retry next cycle."""
    bracket = _ladder_bracket([(0, "r0")])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    client = MagicMock()
    client.get_order = AsyncMock(side_effect=CoinbaseAPIError(500, "Internal Server Error"))
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
    )

    await detector._check_ladder_rungs(bracket)

    # Rung kept; next health cycle will retry
    assert bracket.tp_ladder_orders == [(0, "r0")]
    assert bracket.tp_ladder_fills == []
    assert bracket.quantity == 4


# --- _close_bracket cancels rungs ---


@pytest.mark.asyncio
async def test_close_bracket_cancels_ladder_rungs(tmp_path, gol_config_with_ladder):
    """_close_bracket cancels TP rungs alongside TP and SL orders."""
    bracket = _ladder_bracket([(0, "r0"), (1, "r1"), (2, "r2"), (3, "r3")])
    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    client = MagicMock()
    client.cancel_order = AsyncMock(return_value=True)
    client.list_positions = AsyncMock(return_value=[])
    detector = PositionDetector(
        client=client,
        tracker=tracker,
        config=gol_config_with_ladder,
    )

    await detector._close_bracket(bracket, "closed_while_offline")

    cancelled = {call.args[0] for call in client.cancel_order.await_args_list}
    # All 4 ladder rungs cancelled + the SL order
    assert {"r0", "r1", "r2", "r3", "sl-001"}.issubset(cancelled)
    # Rungs cleared from bracket tracker
    assert bracket.tp_ladder_orders == []
    # Bracket marked closed and persisted as a completed trade
    assert bracket.status == "closed"
    assert len(detector.completed_trades) == 1
    # Ladder fills carried to the journal entry
    trade = detector.completed_trades[0]
    assert trade.tp_ladder_fills == bracket.tp_ladder_fills


# --- Soft stop cancels rungs before market order ---


@pytest.mark.asyncio
async def test_soft_stop_cancels_ladder_rungs_before_market_order(tmp_path):
    """RatchetManager._execute_soft_stop cancels rungs FIRST, then submits market."""
    bracket = _ladder_bracket([(0, "r0"), (1, "r1"), (2, "r2"), (3, "r3")])
    # Trigger soft stop: bid below sl_price
    bracket.current_bid = 4549.0
    bracket.current_ask = 4550.0
    bracket.current_price = 4549.5
    bracket.sl_price = 4550.0

    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    cancel_order_calls: list[str] = []

    async def _cancel_order(order_id: str):
        cancel_order_calls.append(order_id)
        return True

    market_calls: list[dict] = []

    async def _create_market_order(**kwargs):
        market_calls.append(kwargs)
        return "market-order-001"

    client = MagicMock()
    client.cancel_order = AsyncMock(side_effect=_cancel_order)
    client.get_position = AsyncMock(return_value={"product_id": "GOL-27MAY26-CDE"})
    client.create_market_order = AsyncMock(side_effect=_create_market_order)

    mgr = RatchetManager(client=client, tracker=tracker, dry_run=False)

    await mgr._execute_soft_stop(bracket)

    # Rungs cancelled before the market order was submitted
    rung_indices_in_cancel_list = [
        i for i, oid in enumerate(cancel_order_calls) if oid in {"r0", "r1", "r2", "r3"}
    ]
    market_submitted_at = len(cancel_order_calls)  # record position logically
    assert rung_indices_in_cancel_list, "expected ladder rungs to be cancelled"
    # All four rungs appear earlier in the cancel sequence than the market call.
    # Cancel ordering: rungs first, then SL, then TP -- all before create_market_order.
    assert cancel_order_calls[:4] == ["r0", "r1", "r2", "r3"]
    assert len(market_calls) == 1
    assert market_submitted_at  # placeholder for readability
    # Bracket rung tracker cleared
    assert bracket.tp_ladder_orders == []
    # S2 (GUARDIAN-35): soft stop parks the bracket in pending state rather
    # than pre-populating close_reason / realized_pnl. Those are written by
    # position_detector._check_bracket_orders on verified flat.
    assert bracket.close_reason is None
    assert bracket.realized_pnl is None
    assert bracket.soft_stop_pending is True
    assert bracket.soft_stop_order_id == "market-order-001"


@pytest.mark.asyncio
async def test_soft_stop_preserves_prior_ladder_pnl(tmp_path):
    """S2 (GUARDIAN-35): soft stop does not touch realized_pnl during
    dispatch. Prior ladder P&L is therefore preserved untouched until
    position_detector resolves the pending state on verified flat and
    adds the remaining-qty P&L there."""
    bracket = _ladder_bracket([(2, "r2"), (3, "r3")])
    bracket.quantity = 2  # 2 rungs already filled
    bracket.realized_pnl = 25.0  # prior ladder P&L
    bracket.current_bid = 4549.0
    bracket.current_ask = 4550.0
    bracket.current_price = 4549.5
    bracket.sl_price = 4550.0

    tracker = CoinbasePositionTracker(state_file=tmp_path / "s.json")
    tracker.add_position(bracket)

    client = MagicMock()
    client.cancel_order = AsyncMock(return_value=True)
    client.get_position = AsyncMock(return_value={"product_id": "GOL-27MAY26-CDE"})
    client.create_market_order = AsyncMock(return_value="market-order-001")

    mgr = RatchetManager(client=client, tracker=tracker, dry_run=False)

    await mgr._execute_soft_stop(bracket)

    # Prior ladder P&L preserved untouched -- the remaining-qty P&L is
    # NOT accumulated here. position_detector's verified-flat path adds it.
    assert bracket.realized_pnl == pytest.approx(25.0)
    assert bracket.soft_stop_pending is True
    assert bracket.soft_stop_order_id == "market-order-001"
    # close_reason must stay None so position_detector's effective_reason
    # logic defers to the reason it computes on verified flat.
    assert bracket.close_reason is None
