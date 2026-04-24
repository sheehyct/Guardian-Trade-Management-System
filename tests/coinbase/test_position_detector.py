"""Tests for Coinbase PositionDetector -- adoption, offline close, order health, discovery."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.models import CompletedFuturesTrade
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.list_positions = AsyncMock(return_value=[])
    client.get_position = AsyncMock(return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"})
    client.list_open_orders = AsyncMock(return_value=[])
    client.create_limit_order = AsyncMock(return_value="tp-order-001")
    client.create_stop_limit_order = AsyncMock(return_value="sl-order-001")
    client.get_order = AsyncMock(return_value={"status": "OPEN"})
    return client


@pytest.fixture
def tracker(tmp_path):
    return CoinbasePositionTracker(state_file=tmp_path / "test_state.json")


@pytest.fixture
def detector(mock_client, tracker, coinbase_config):
    return PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
        dry_run=False,
    )


BROKER_LONG_POSITION = {
    "product_id": "CL-28MAR26-CDE",
    "side": "LONG",
    "avg_entry_price": "68.00",
    "number_of_contracts": "1",
}


# ---------------------------------------------------------------------------
# Position detection / adoption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detect_new_position_adopted(detector, mock_client, tracker):
    """Broker has a position not in the tracker -- should adopt it with TP/SL."""
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 1
    bracket = new_brackets[0]
    assert bracket.product_id == "CL-28MAR26-CDE"
    assert bracket.side == "LONG"
    assert bracket.entry_price == 68.00
    assert bracket.quantity == 1
    # TP = 68.00 + 150 * 0.01 = 69.50
    assert bracket.tp_price == 69.50
    # Soft stop (Phase 3): entry - default_sl_ticks * tick_size = 68.00 - 0.80 = 67.20
    assert bracket.sl_price == 67.20
    # Broker disaster stop (Phase 3): entry - default_sl_ticks * multiplier * tick_size
    # = 68.00 - 80 * 1.5 * 0.01 = 66.80
    assert bracket.broker_sl_price == pytest.approx(66.80)
    assert bracket.disaster_stop_multiplier == 1.5
    assert bracket.tp_order_id == "tp-order-001"
    assert bracket.sl_order_id == "sl-order-001"
    assert bracket.status == "monitoring"
    # Should be persisted in the tracker
    assert tracker.get_position("CL-28MAR26-CDE") is not None
    # TP and SL orders should have been placed
    mock_client.create_limit_order.assert_awaited_once()
    mock_client.create_stop_limit_order.assert_awaited_once()
    # Phase 3: stop order trigger is at disaster level, not soft-stop level
    sl_call_kwargs = mock_client.create_stop_limit_order.call_args.kwargs
    assert sl_call_kwargs["stop_price"] == "66.8"


@pytest.mark.asyncio
async def test_adopt_long_places_disaster_stop_at_wider_offset(detector, mock_client, tracker):
    """Phase 3 success gate: LONG adoption places broker disaster stop at
    entry - default_sl_ticks * disaster_stop_multiplier * tick_size."""
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])
    await detector.detect_positions()
    bracket = tracker.get_position("CL-28MAR26-CDE")
    assert bracket is not None
    # Soft stop is the normal default_sl_ticks distance
    assert bracket.sl_price == pytest.approx(67.20)
    # Disaster stop sits FURTHER from entry than the soft stop
    assert bracket.broker_sl_price < bracket.sl_price
    # Distance: exactly default_sl_ticks * multiplier in ticks
    disaster_ticks = (bracket.entry_price - bracket.broker_sl_price) / bracket.tick_size
    assert disaster_ticks == pytest.approx(80 * 1.5)


@pytest.mark.asyncio
async def test_adopt_short_places_disaster_stop_at_wider_offset(detector, mock_client, tracker):
    """Phase 3 success gate: SHORT adoption places broker disaster stop at
    entry + default_sl_ticks * disaster_stop_multiplier * tick_size."""
    short_position = {
        "product_id": "CL-28MAR26-CDE",
        "side": "SHORT",
        "avg_entry_price": "68.00",
        "number_of_contracts": "1",
    }
    mock_client.list_positions = AsyncMock(return_value=[short_position])
    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "SHORT"}
    )
    await detector.detect_positions()
    bracket = tracker.get_position("CL-28MAR26-CDE")
    assert bracket is not None
    # Soft stop sits default_sl_ticks ABOVE entry for SHORT
    assert bracket.sl_price == pytest.approx(68.80)
    # Disaster stop sits FURTHER from entry (higher for SHORT)
    assert bracket.broker_sl_price > bracket.sl_price
    disaster_ticks = (bracket.broker_sl_price - bracket.entry_price) / bracket.tick_size
    assert disaster_ticks == pytest.approx(80 * 1.5)


@pytest.mark.asyncio
async def test_detect_existing_position_resumed(detector, mock_client, tracker, sample_bracket):
    """Broker has a position already tracked -- should skip, no new orders."""
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 0
    mock_client.create_limit_order.assert_not_awaited()
    mock_client.create_stop_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_detect_position_no_instrument_config(detector, mock_client):
    """Product with no matching instrument config -- should be skipped."""
    unknown_position = {
        "product_id": "ZZ-UNKNOWN-FUT",
        "side": "LONG",
        "avg_entry_price": "100.00",
        "number_of_contracts": "1",
    }
    mock_client.list_positions = AsyncMock(return_value=[unknown_position])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 0
    mock_client.create_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_detect_api_failure_returns_empty(detector, mock_client):
    """list_positions raises CoinbaseAPIError -- should return empty list."""
    mock_client.list_positions = AsyncMock(
        side_effect=CoinbaseAPIError(500, "Internal Server Error")
    )

    new_brackets = await detector.detect_positions()

    assert new_brackets == []


# ---------------------------------------------------------------------------
# S1a skip_products (GUARDIAN-33)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skip_products_prevents_adoption(detector, mock_client, tracker):
    """A product_id in skip_set must NOT be adopted, even if broker has a
    position for it. This is the startup-menu "skip this session" guarantee.
    """
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])

    new_brackets = await detector.detect_positions(skip_products={"CL-28MAR26-CDE"})

    assert new_brackets == []
    assert tracker.get_position("CL-28MAR26-CDE") is None
    # No TP or SL orders placed for a skipped product.
    mock_client.create_limit_order.assert_not_awaited()
    mock_client.create_stop_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_skip_products_none_is_backward_compatible(detector, mock_client, tracker):
    """skip_products defaulting to None preserves pre-S1a behavior."""
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 1
    assert tracker.get_position("CL-28MAR26-CDE") is not None


@pytest.mark.asyncio
async def test_skip_products_filters_only_matching_ids(detector, mock_client, tracker):
    """Skipping one product should not affect other products in the same scan."""
    second_position = {
        "product_id": "OTHER-PROD",
        "side": "LONG",
        "avg_entry_price": "100.00",
        "number_of_contracts": "1",
    }
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION, second_position])

    new_brackets = await detector.detect_positions(skip_products={"CL-28MAR26-CDE"})

    # Only CL skipped; OTHER-PROD may or may not adopt based on whether its
    # config exists. What matters is CL was NOT adopted.
    assert all(b.product_id != "CL-28MAR26-CDE" for b in new_brackets)
    assert tracker.get_position("CL-28MAR26-CDE") is None


# ---------------------------------------------------------------------------
# S1b long_term_hold (GUARDIAN-34)
# ---------------------------------------------------------------------------


BROKER_LONG_3_CONTRACTS = {
    "product_id": "CL-28MAR26-CDE",
    "side": "LONG",
    "avg_entry_price": "68.00",
    "number_of_contracts": "3",
}


@pytest.mark.asyncio
async def test_long_term_hold_default_zero_leaves_quantity_unchanged(
    detector, mock_client, tracker
):
    """Default long_term_hold=0 preserves pre-S1b behavior: bracket.quantity
    and bracket.managed_quantity both equal the broker total."""
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 1
    b = new_brackets[0]
    assert b.quantity == 3
    assert b.managed_quantity == 3
    assert b.broker_observed_quantity_at_adoption == 3


@pytest.mark.asyncio
async def test_long_term_hold_reduces_managed_slice(
    mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path
):
    """long_term_hold=1 on broker qty=3 yields managed_quantity=2 and
    broker_observed_quantity_at_adoption=3. Orders size against managed slice."""
    from guardian.coinbase.config import CoinbaseGuardianConfig, InstrumentConfig

    cl_with_hold = InstrumentConfig(**{**cl_instrument.model_dump(), "long_term_hold": 1})
    config_with_hold = CoinbaseGuardianConfig(
        api=coinbase_api_config,
        dry_run=True,
        state_file=tmp_path / "s.json",
        trade_journal_path=tmp_path / "j.jsonl",
        log_dir=tmp_path / "logs",
        health_file=tmp_path / "h.json",
        instruments={"CL": cl_with_hold},
    )
    detector_with_hold = PositionDetector(
        client=mock_client, tracker=tracker, config=config_with_hold, dry_run=False
    )
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])

    new_brackets = await detector_with_hold.detect_positions()

    assert len(new_brackets) == 1
    b = new_brackets[0]
    # Managed slice is broker_qty - long_term_hold = 3 - 1 = 2
    assert b.quantity == 2
    assert b.managed_quantity == 2
    # Broker total preserved for add-on detection in commit (b)
    assert b.broker_observed_quantity_at_adoption == 3
    # Orders sized against managed slice, not broker total
    tp_call = mock_client.create_limit_order.call_args
    assert tp_call.kwargs["size"] == "2"
    sl_call = mock_client.create_stop_limit_order.call_args
    assert sl_call.kwargs["size"] == "2"


@pytest.mark.asyncio
async def test_long_term_hold_ge_detected_refuses_adoption(
    mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, caplog
):
    """long_term_hold >= detected_qty leaves nothing to manage: adoption
    refused, ERROR logged, no orders placed, bracket not added to tracker."""
    import logging
    from guardian.coinbase.config import CoinbaseGuardianConfig, InstrumentConfig

    cl_with_hold = InstrumentConfig(**{**cl_instrument.model_dump(), "long_term_hold": 3})
    config_with_hold = CoinbaseGuardianConfig(
        api=coinbase_api_config,
        dry_run=True,
        state_file=tmp_path / "s.json",
        trade_journal_path=tmp_path / "j.jsonl",
        log_dir=tmp_path / "logs",
        health_file=tmp_path / "h.json",
        instruments={"CL": cl_with_hold},
    )
    detector_with_hold = PositionDetector(
        client=mock_client, tracker=tracker, config=config_with_hold, dry_run=False
    )
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])

    with caplog.at_level(logging.ERROR, logger="guardian.coinbase.detector"):
        new_brackets = await detector_with_hold.detect_positions()

    assert new_brackets == []
    assert tracker.get_position("CL-28MAR26-CDE") is None
    mock_client.create_limit_order.assert_not_awaited()
    mock_client.create_stop_limit_order.assert_not_awaited()
    assert any("long_term_hold" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ladder_rung_fill_decrements_both_quantity_and_managed(
    detector, mock_client, tracker
):
    """TP rung fill decrements bracket.quantity AND bracket.managed_quantity
    in lock-step. Required so the S1a reconciliation invariant (broker_qty
    >= managed_quantity) continues to hold after partial fills."""
    from guardian.coinbase.models import RatchetBracket

    bracket = RatchetBracket(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        entry_price=68.00,
        quantity=3,
        managed_quantity=3,
        broker_observed_quantity_at_adoption=3,
        tp_price=None,
        sl_price=67.20,
        sl_order_id="sl-1",
        status="monitoring",
        ratchet_step=50,
        sl_trail_ratio=0.6,
        breakeven_threshold=50,
        breakeven_buffer=5,
        max_ratchets=10,
        tick_size=0.01,
        tick_value=1.00,
        instrument_name="Micro Crude Oil",
        tp_ladder_rungs=[{"ticks": 100, "qty_pct": 1.0}],
        tp_ladder_orders=[(0, "r0")],
        max_favorable_price=68.00,
        max_adverse_price=68.00,
        current_price=68.00,
    )
    tracker.add_position(bracket)
    mock_client.get_order = AsyncMock(
        return_value={
            "status": "FILLED",
            "filled_size": "1",
            "average_filled_price": "69.00",
            "last_fill_time": "2026-04-23T14:00:00Z",
        }
    )

    await detector._check_ladder_rungs(bracket)

    assert bracket.quantity == 2
    # managed_quantity must decrement alongside -- otherwise reconciliation
    # after a partial fill would flag the bracket as mismatched on next
    # startup (broker_qty=2 < managed_quantity=3).
    assert bracket.managed_quantity == 2


# ---------------------------------------------------------------------------
# S1b add-on FIFO-fungibility WARNING (GUARDIAN-34)
# ---------------------------------------------------------------------------


def _detector_with_long_term_hold(
    mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, hold: int
):
    """Build a detector whose CL instrument has the given long_term_hold."""
    from guardian.coinbase.config import CoinbaseGuardianConfig, InstrumentConfig

    inst = InstrumentConfig(**{**cl_instrument.model_dump(), "long_term_hold": hold})
    cfg = CoinbaseGuardianConfig(
        api=coinbase_api_config,
        dry_run=True,
        state_file=tmp_path / "s.json",
        trade_journal_path=tmp_path / "j.jsonl",
        log_dir=tmp_path / "logs",
        health_file=tmp_path / "h.json",
        instruments={"CL": inst},
    )
    return PositionDetector(client=mock_client, tracker=tracker, config=cfg, dry_run=False)


@pytest.mark.asyncio
async def test_addon_warning_fires_when_long_term_hold_active(
    mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, caplog
):
    """Add-on after adoption while long_term_hold > 0 must log a WARNING."""
    import logging

    detector = _detector_with_long_term_hold(
        mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, hold=1
    )
    # Step 1: adopt with broker_qty=3, long_term_hold=1 -> managed=2, observed=3
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])
    await detector.detect_positions()
    # Step 2: operator adds a contract -> broker qty now 4, managed still 2
    grown_position = {**BROKER_LONG_3_CONTRACTS, "number_of_contracts": "4"}
    mock_client.list_positions = AsyncMock(return_value=[grown_position])
    mock_client.get_position = AsyncMock(return_value=grown_position)

    with caplog.at_level(logging.WARNING, logger="guardian.coinbase.detector"):
        await detector.detect_positions()

    warnings = [r for r in caplog.records if "ADD-ON DETECTED" in r.message]
    assert len(warnings) == 1
    msg = warnings[0].message
    assert "3 -> 4" in msg
    assert "FIFO" in msg


@pytest.mark.asyncio
async def test_addon_warning_silent_when_no_long_term_hold(detector, mock_client, tracker, caplog):
    """Without long_term_hold, an add-on is a plain scale-in; no WARNING."""
    import logging

    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])
    await detector.detect_positions()
    grown_position = {**BROKER_LONG_3_CONTRACTS, "number_of_contracts": "5"}
    mock_client.list_positions = AsyncMock(return_value=[grown_position])

    with caplog.at_level(logging.WARNING, logger="guardian.coinbase.detector"):
        await detector.detect_positions()

    assert not any("ADD-ON DETECTED" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_addon_warning_is_one_shot_per_bracket_lifetime(
    mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, caplog
):
    """Repeated scans after the add-on must not re-log the WARNING. One
    WARNING per bracket lifetime keeps the log signal-to-noise high."""
    import logging

    detector = _detector_with_long_term_hold(
        mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, hold=1
    )
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])
    await detector.detect_positions()
    grown_position = {**BROKER_LONG_3_CONTRACTS, "number_of_contracts": "4"}
    mock_client.list_positions = AsyncMock(return_value=[grown_position])

    with caplog.at_level(logging.WARNING, logger="guardian.coinbase.detector"):
        await detector.detect_positions()
        await detector.detect_positions()
        await detector.detect_positions()

    warnings = [r for r in caplog.records if "ADD-ON DETECTED" in r.message]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_addon_warning_resets_after_close_and_readopt(
    mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, caplog
):
    """After a close, the warned flag clears so a fresh adoption can warn
    again on the first add-on against the new bracket."""
    import logging

    detector = _detector_with_long_term_hold(
        mock_client, tracker, coinbase_api_config, cl_instrument, tmp_path, hold=1
    )
    # _close_bracket cancels remaining TP/SL orders; the fixture doesn't
    # mock cancel_order because most tests don't reach the close path.
    mock_client.cancel_order = AsyncMock(return_value=True)
    # Adopt, grow, warn, close -- the warned flag should be cleared on close.
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])
    await detector.detect_positions()
    grown = {**BROKER_LONG_3_CONTRACTS, "number_of_contracts": "4"}
    mock_client.list_positions = AsyncMock(return_value=[grown])
    await detector.detect_positions()
    # Close via offline-close detection
    mock_client.list_positions = AsyncMock(return_value=[])
    await detector.detect_positions()
    assert tracker.get_position("CL-28MAR26-CDE") is None
    # Re-adopt + add-on
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_3_CONTRACTS])
    await detector.detect_positions()
    grown_again = {**BROKER_LONG_3_CONTRACTS, "number_of_contracts": "5"}
    mock_client.list_positions = AsyncMock(return_value=[grown_again])

    with caplog.at_level(logging.WARNING, logger="guardian.coinbase.detector"):
        await detector.detect_positions()

    assert any("ADD-ON DETECTED" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Offline close detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_offline_close_detected(detector, mock_client, tracker, sample_bracket):
    """Tracked position not on broker -- should be removed from tracker."""
    tracker.add_position(sample_bracket)
    # Broker returns no positions
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    assert tracker.get_position("CL-28MAR26-CDE") is None


@pytest.mark.asyncio
async def test_offline_close_completed_trade_created(
    detector, mock_client, tracker, sample_bracket
):
    """Offline close should journal a CompletedFuturesTrade with correct fields."""
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    trades = detector.completed_trades
    assert len(trades) == 1
    trade = trades[0]
    assert isinstance(trade, CompletedFuturesTrade)
    assert trade.product_id == "CL-28MAR26-CDE"
    assert trade.side == "LONG"
    assert trade.entry_price == 68.00
    assert trade.quantity == 1
    assert trade.close_reason == "closed_while_offline"
    assert trade.instrument_name == "Micro Crude Oil"
    assert trade.ratchet_count == 0
    assert trade.exit_time is not None
    assert trade.entry_time is not None
    assert trade.max_favorable_price == 68.00
    assert trade.max_adverse_price == 68.00
    assert trade.final_tp_price == 69.50
    assert trade.final_sl_price == 67.20


@pytest.mark.asyncio
async def test_close_bracket_uses_preset_close_reason(
    detector, mock_client, tracker, sample_bracket
):
    """If bracket.close_reason is already set (e.g. by soft stop),
    _close_bracket uses that instead of 'closed_while_offline'."""
    sample_bracket.close_reason = "soft_stop"
    sample_bracket.realized_pnl = -15.50
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    trades = detector.completed_trades
    assert len(trades) == 1
    assert trades[0].close_reason == "soft_stop"
    assert trades[0].realized_pnl == -15.50


@pytest.mark.asyncio
async def test_offline_close_computes_pnl(detector, mock_client, tracker, sample_bracket):
    """Offline close should compute realized_pnl from entry/exit prices."""
    sample_bracket.current_price = 68.50  # moved up from 68.00 entry
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    trades = detector.completed_trades
    assert len(trades) == 1
    # LONG: (68.50 - 68.00) / 0.01 * 1.00 * 1 = 50.00
    assert trades[0].realized_pnl == pytest.approx(50.00)


@pytest.mark.asyncio
async def test_offline_close_includes_tick_fields(detector, mock_client, tracker, sample_bracket):
    """Completed trade should include tick_size and tick_value for analysis."""
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    trades = detector.completed_trades
    assert len(trades) == 1
    assert trades[0].tick_size == 0.01
    assert trades[0].tick_value == 1.00


def test_journal_reload_on_startup(mock_client, tracker, coinbase_config):
    """Journal file is loaded on startup, preserving trades across restarts."""
    journal_data = [
        {
            "product_id": "GOL-27MAY26-CDE",
            "side": "LONG",
            "entry_price": 4560.0,
            "exit_price": 4570.0,
            "quantity": 3,
            "instrument_name": "Nano Gold",
            "realized_pnl": 30.0,
            "close_reason": "soft_stop",
            "ratchet_count": 2,
            "hold_duration_seconds": 300.0,
            "entry_time": "2026-03-30T11:00:00",
            "exit_time": "2026-03-30T11:05:00",
            "max_favorable_price": 4575.0,
            "max_adverse_price": 4555.0,
            "final_sl_price": 4565.0,
            "final_tp_price": 4600.0,
            "tick_size": 0.10,
            "tick_value": 0.10,
        }
    ]
    coinbase_config.trade_journal_path.write_text(
        "\n".join(json.dumps(t) for t in journal_data) + "\n"
    )

    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
    )

    assert len(detector.completed_trades) == 1
    assert detector.completed_trades[0].product_id == "GOL-27MAY26-CDE"
    assert detector.completed_trades[0].realized_pnl == 30.0
    assert detector.completed_trades[0].tick_size == 0.10


@pytest.mark.asyncio
async def test_journal_reload_appends_new_trades(
    mock_client, tracker, coinbase_config, sample_bracket
):
    """New trades are appended to the reloaded journal, not overwriting."""
    old_trade = {
        "product_id": "GOL-27MAY26-CDE",
        "side": "LONG",
        "entry_price": 4560.0,
        "exit_price": 4570.0,
        "quantity": 3,
        "instrument_name": "Nano Gold",
        "realized_pnl": 30.0,
        "close_reason": "soft_stop",
        "ratchet_count": 2,
        "hold_duration_seconds": 300.0,
        "entry_time": "2026-03-30T11:00:00",
        "exit_time": "2026-03-30T11:05:00",
        "max_favorable_price": 4575.0,
        "max_adverse_price": 4555.0,
        "final_sl_price": 4565.0,
        "final_tp_price": 4600.0,
    }
    coinbase_config.trade_journal_path.write_text(json.dumps(old_trade) + "\n")

    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
    )
    assert len(detector.completed_trades) == 1

    # Close a new position -- should append, not overwrite
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[])
    await detector.detect_positions()

    assert len(detector.completed_trades) == 2
    assert detector.completed_trades[0].product_id == "GOL-27MAY26-CDE"
    assert detector.completed_trades[1].product_id == "CL-28MAR26-CDE"

    # Verify persisted file has both trades (JSONL: one per line)
    lines = [ln for ln in coinbase_config.trade_journal_path.read_text().splitlines() if ln.strip()]
    assert len(lines) == 2


def test_journal_reload_handles_missing_file(mock_client, tracker, coinbase_config):
    """Missing journal file is handled gracefully (empty trades list)."""
    # Don't create the file -- should not error
    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
    )
    assert len(detector.completed_trades) == 0


def test_journal_reload_handles_corrupt_file(mock_client, tracker, coinbase_config):
    """Corrupt journal file is handled gracefully (empty trades list)."""
    coinbase_config.trade_journal_path.write_text("not valid json{{{")

    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
    )
    assert len(detector.completed_trades) == 0


def test_journal_reload_handles_non_trade_line(mock_client, tracker, coinbase_config):
    """Line with missing required fields is skipped gracefully."""
    coinbase_config.trade_journal_path.write_text(json.dumps({"key": "value"}) + "\n")

    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
    )
    assert len(detector.completed_trades) == 0


def test_journal_reload_skips_corrupt_entries(mock_client, tracker, coinbase_config):
    """One corrupt entry should not prevent loading the rest."""
    good_trade = {
        "product_id": "GOL-27MAY26-CDE",
        "side": "LONG",
        "entry_price": 4560.0,
        "exit_price": 4570.0,
        "quantity": 3,
        "instrument_name": "Nano Gold",
        "realized_pnl": 30.0,
        "close_reason": "soft_stop",
        "ratchet_count": 2,
        "hold_duration_seconds": 300.0,
        "entry_time": "2026-03-30T11:00:00",
        "exit_time": "2026-03-30T11:05:00",
        "max_favorable_price": 4575.0,
        "max_adverse_price": 4555.0,
        "final_sl_price": 4565.0,
        "final_tp_price": 4600.0,
    }
    corrupt_line = json.dumps({"garbage": True})  # missing required fields
    lines = [json.dumps(good_trade), corrupt_line, json.dumps(good_trade)]
    coinbase_config.trade_journal_path.write_text("\n".join(lines) + "\n")

    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
    )
    # Should load 2 out of 3 (skipping the corrupt one)
    assert len(detector.completed_trades) == 2


# ---------------------------------------------------------------------------
# Order health check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_check_sl_missing_recreated(detector, mock_client, tracker, sample_bracket):
    """SL order no longer open -- new SL should be placed."""
    sample_bracket.tp_order_id = "tp-existing-001"
    sample_bracket.sl_order_id = "sl-missing-001"
    tracker.add_position(sample_bracket)

    # get_position returns the position (still on broker)
    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )

    # get_order: TP is OPEN, SL is CANCELLED
    async def mock_get_order(order_id):
        if order_id == "tp-existing-001":
            return {"status": "OPEN"}
        elif order_id == "sl-missing-001":
            return {"status": "CANCELLED"}
        return None

    mock_client.get_order = AsyncMock(side_effect=mock_get_order)

    await detector.check_order_health()

    # SL should have been recreated
    mock_client.create_stop_limit_order.assert_awaited_once()
    # TP should NOT have been recreated
    mock_client.create_limit_order.assert_not_awaited()
    # The bracket should have the new SL order id
    bracket = tracker.get_position("CL-28MAR26-CDE")
    assert bracket.sl_order_id == "sl-order-001"


@pytest.mark.asyncio
async def test_health_check_tp_missing_recreated(detector, mock_client, tracker, sample_bracket):
    """TP order no longer open -- new TP should be placed."""
    sample_bracket.tp_order_id = "tp-missing-001"
    sample_bracket.sl_order_id = "sl-existing-001"
    tracker.add_position(sample_bracket)

    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )

    async def mock_get_order(order_id):
        if order_id == "sl-existing-001":
            return {"status": "OPEN"}
        elif order_id == "tp-missing-001":
            return {"status": "FILLED"}
        return None

    mock_client.get_order = AsyncMock(side_effect=mock_get_order)

    await detector.check_order_health()

    mock_client.create_limit_order.assert_awaited_once()
    mock_client.create_stop_limit_order.assert_not_awaited()
    bracket = tracker.get_position("CL-28MAR26-CDE")
    assert bracket.tp_order_id == "tp-order-001"


@pytest.mark.asyncio
async def test_health_check_position_gone_closed(detector, mock_client, tracker, sample_bracket):
    """Position no longer on broker -- bracket should be closed and removed."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "sl-001"
    tracker.add_position(sample_bracket)

    # get_position returns None (position gone)
    mock_client.get_position = AsyncMock(return_value=None)
    # cancel_order needed for cleanup of remaining TP/SL
    mock_client.cancel_order = AsyncMock(return_value=True)

    await detector.check_order_health()

    # Remaining TP and SL orders should have been cancelled
    assert mock_client.cancel_order.await_count == 2
    mock_client.cancel_order.assert_any_await("tp-001")
    mock_client.cancel_order.assert_any_await("sl-001")
    # Position should have been removed from tracker
    assert tracker.get_position("CL-28MAR26-CDE") is None
    # A completed trade should have been journaled
    trades = detector.completed_trades
    assert len(trades) == 1
    assert trades[0].close_reason == "closed_while_offline"


@pytest.mark.asyncio
async def test_health_check_disaster_stop_fill_sets_close_reason(
    detector, mock_client, tracker, sample_bracket
):
    """Phase 3: when the disaster stop fills (terminal FILLED) and the
    position is gone on the broker, the journal records the close as
    'disaster_stop_triggered' instead of the generic 'closed_while_offline'."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "disaster-sl-001"
    tracker.add_position(sample_bracket)

    # Position gone on broker
    mock_client.get_position = AsyncMock(return_value=None)
    # get_order for disaster SL returns FILLED with non-zero fill size
    mock_client.get_order = AsyncMock(return_value={"status": "FILLED", "filled_size": "1"})
    mock_client.cancel_order = AsyncMock(return_value=True)

    await detector.check_order_health()

    # Journal attributes the close to the disaster stop
    trades = detector.completed_trades
    assert len(trades) == 1
    assert trades[0].close_reason == "disaster_stop_triggered"


@pytest.mark.asyncio
async def test_health_check_disaster_stop_open_keeps_closed_while_offline(
    detector, mock_client, tracker, sample_bracket
):
    """Phase 3: if the position is gone but the disaster stop is still OPEN
    (e.g. user manually closed the position), close_reason stays at the
    default 'closed_while_offline' -- do not falsely attribute to disaster."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "disaster-sl-001"
    tracker.add_position(sample_bracket)

    mock_client.get_position = AsyncMock(return_value=None)
    mock_client.get_order = AsyncMock(return_value={"status": "OPEN"})
    mock_client.cancel_order = AsyncMock(return_value=True)

    await detector.check_order_health()

    trades = detector.completed_trades
    assert len(trades) == 1
    assert trades[0].close_reason == "closed_while_offline"


@pytest.mark.asyncio
async def test_health_check_skips_sl_in_flight(
    mock_client, tracker, coinbase_config, sample_bracket
):
    """Health check should skip brackets whose product_id is in the
    sl_in_flight set (cancel-replace in progress from RatchetManager)."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "sl-being-replaced"
    tracker.add_position(sample_bracket)

    # Simulate in-flight SL operation
    sl_in_flight = {sample_bracket.product_id}
    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
        sl_in_flight=sl_in_flight,
    )

    await detector.check_order_health()

    # Health check should NOT have queried position or orders
    mock_client.get_position.assert_not_awaited()
    mock_client.get_order.assert_not_awaited()
    # No orders recreated
    mock_client.create_stop_limit_order.assert_not_awaited()
    mock_client.create_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_health_check_proceeds_when_not_in_flight(
    mock_client, tracker, coinbase_config, sample_bracket
):
    """Health check proceeds normally when product_id is NOT in sl_in_flight."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "sl-001"
    tracker.add_position(sample_bracket)

    # Empty in-flight set -- should proceed normally
    sl_in_flight: set[str] = set()
    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
        sl_in_flight=sl_in_flight,
    )

    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )

    await detector.check_order_health()

    # Health check DID query position and orders
    mock_client.get_position.assert_awaited_once()
    mock_client.get_order.assert_awaited()


# ---------------------------------------------------------------------------
# S3 (GUARDIAN-35) Per-scan divergence detection + on_position_diverged hook
# ---------------------------------------------------------------------------


class TestPerScanDivergenceDetection:
    """S3 (GUARDIAN-35): detect_positions() runs detect_mismatches against the
    fetched broker positions BEFORE adoption. Divergent brackets transition
    to status="diverged", gain diverged_at + diverged_reason, fire the
    on_position_diverged hook, and get persisted.

    The 04-22 SLR incident: bracket tracked LONG 2c @ 78.015, broker held
    SHORT 1c. Under pre-S3 code the event loop resumed management and fired
    a soft-stop SELL 2c, extending the short. Under S3 the bracket is
    transitioned to diverged on the first scan after startup, halting all
    management activity.
    """

    @pytest.mark.asyncio
    async def test_slr_incident_shape_marks_bracket_diverged(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """Tracker LONG, broker SHORT (smaller qty). Exact 04-22 shape."""
        sample_bracket.side = "LONG"
        sample_bracket.quantity = 2
        sample_bracket.managed_quantity = 2
        tracker.add_position(sample_bracket)

        mock_client.list_positions = AsyncMock(
            return_value=[
                {
                    "product_id": "CL-28MAR26-CDE",
                    "side": "SHORT",
                    "number_of_contracts": "1",
                    "avg_entry_price": "68.50",
                }
            ]
        )

        fired: list[tuple[str, str]] = []

        def _hook(bracket, reason: str) -> None:
            fired.append((bracket.product_id, reason))

        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            on_position_diverged=_hook,
        )

        await detector.detect_positions()

        b = tracker.get_position("CL-28MAR26-CDE")
        assert b is not None
        assert b.status == "diverged"
        assert b.diverged_at is not None
        assert "side diverges" in b.diverged_reason
        assert "quantity too low" in b.diverged_reason
        # Hook fired exactly once with matching product_id + reason
        assert len(fired) == 1
        assert fired[0][0] == "CL-28MAR26-CDE"
        assert "side diverges" in fired[0][1]

    @pytest.mark.asyncio
    async def test_matching_position_no_divergence_no_hook(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """Broker matches tracker -> no divergence, no hook, no state change."""
        sample_bracket.side = "LONG"
        sample_bracket.quantity = 1
        sample_bracket.managed_quantity = 1
        tracker.add_position(sample_bracket)

        mock_client.list_positions = AsyncMock(
            return_value=[
                {
                    "product_id": "CL-28MAR26-CDE",
                    "side": "LONG",
                    "number_of_contracts": "1",
                    "avg_entry_price": "68.00",
                }
            ]
        )

        fired: list[tuple[str, str]] = []
        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            on_position_diverged=lambda b, r: fired.append((b.product_id, r)),
        )

        await detector.detect_positions()

        b = tracker.get_position("CL-28MAR26-CDE")
        assert b.status == "monitoring"
        assert b.diverged_at is None
        assert fired == []

    @pytest.mark.asyncio
    async def test_quantity_reduction_detected(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """Broker holds fewer contracts than managed_quantity -> divergence."""
        sample_bracket.side = "LONG"
        sample_bracket.quantity = 5
        sample_bracket.managed_quantity = 3
        tracker.add_position(sample_bracket)

        mock_client.list_positions = AsyncMock(
            return_value=[
                {
                    "product_id": "CL-28MAR26-CDE",
                    "side": "LONG",
                    "number_of_contracts": "2",  # below managed_quantity=3
                    "avg_entry_price": "68.00",
                }
            ]
        )

        fired: list = []
        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            on_position_diverged=lambda b, r: fired.append((b, r)),
        )

        await detector.detect_positions()

        b = tracker.get_position("CL-28MAR26-CDE")
        assert b.status == "diverged"
        assert "quantity too low" in b.diverged_reason
        assert len(fired) == 1

    @pytest.mark.asyncio
    async def test_hook_exception_does_not_abort_transition(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """A buggy hook (e.g. Telegram send timing out) must not stop the
        bracket from being marked diverged. The whole point of divergence
        detection is safety; alert delivery is best-effort."""
        sample_bracket.side = "LONG"
        tracker.add_position(sample_bracket)

        mock_client.list_positions = AsyncMock(
            return_value=[
                {
                    "product_id": "CL-28MAR26-CDE",
                    "side": "SHORT",
                    "number_of_contracts": "1",
                    "avg_entry_price": "68.00",
                }
            ]
        )

        def _bad_hook(bracket, reason):
            raise RuntimeError("simulated telegram timeout")

        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            on_position_diverged=_bad_hook,
        )

        await detector.detect_positions()

        b = tracker.get_position("CL-28MAR26-CDE")
        assert b.status == "diverged"
        assert b.diverged_reason is not None

    @pytest.mark.asyncio
    async def test_already_diverged_bracket_does_not_re_fire_hook(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """Once flagged, subsequent scans must not re-fire the hook.
        detect_mismatches skips status='diverged' brackets, so the hook
        stays silent until the operator clears the divergence (via
        restart + S1a menu)."""
        sample_bracket.side = "LONG"
        sample_bracket.status = "diverged"
        sample_bracket.diverged_at = datetime.now()
        sample_bracket.diverged_reason = "pre-existing divergence from prior scan"
        tracker.add_position(sample_bracket)

        # Broker still disagrees -- if detect_mismatches forgot to skip
        # diverged brackets, the hook would fire again here.
        mock_client.list_positions = AsyncMock(
            return_value=[
                {
                    "product_id": "CL-28MAR26-CDE",
                    "side": "SHORT",
                    "number_of_contracts": "1",
                    "avg_entry_price": "68.00",
                }
            ]
        )

        fired: list = []
        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
            on_position_diverged=lambda b, r: fired.append(b.product_id),
        )

        await detector.detect_positions()

        assert fired == []

    @pytest.mark.asyncio
    async def test_no_hook_callback_still_transitions_bracket(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """Bracket transition to diverged must happen even when no hook is
        wired -- the safety mechanism is the state transition, not the alert."""
        sample_bracket.side = "LONG"
        tracker.add_position(sample_bracket)

        mock_client.list_positions = AsyncMock(
            return_value=[
                {
                    "product_id": "CL-28MAR26-CDE",
                    "side": "SHORT",
                    "number_of_contracts": "1",
                    "avg_entry_price": "68.00",
                }
            ]
        )

        # No on_position_diverged param
        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
        )

        await detector.detect_positions()

        b = tracker.get_position("CL-28MAR26-CDE")
        assert b.status == "diverged"
        assert b.diverged_reason is not None


# ---------------------------------------------------------------------------
# S3 (GUARDIAN-35) Diverged-bracket skip guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_check_skips_diverged_bracket(detector, mock_client, tracker, sample_bracket):
    """S3: diverged brackets must not be health-checked -- we don't trust
    the bracket's side/quantity fields and re-placing TP/SL against stale
    bracket state would race orders into a position we can't reason about.
    """
    sample_bracket.status = "diverged"
    sample_bracket.diverged_at = datetime.now()
    sample_bracket.diverged_reason = "side diverges (LONG tracked, SHORT on broker)"
    sample_bracket.tp_order_id = None
    sample_bracket.sl_order_id = None
    tracker.add_position(sample_bracket)

    await detector.check_order_health()

    # Health check should NOT have queried position or orders for the diverged bracket
    mock_client.get_position.assert_not_awaited()
    mock_client.create_stop_limit_order.assert_not_awaited()
    mock_client.create_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_for_addon_skipped_on_diverged_bracket(
    detector, mock_client, tracker, sample_bracket, cl_instrument
):
    """S3: _check_for_addon compares broker_qty against adoption snapshot,
    which is meaningless once divergence is detected. Skip entirely to avoid
    noisy warnings against a bracket whose quantity fields we no longer trust.
    """
    # Configure long_term_hold so the add-on path is active
    cl_instrument.long_term_hold = 1
    sample_bracket.status = "diverged"
    sample_bracket.diverged_at = datetime.now()
    sample_bracket.diverged_reason = "broker went flat while bracket tracked LONG"
    sample_bracket.broker_observed_quantity_at_adoption = 2

    # Call directly with a broker-position dict showing growth
    broker_pos = {
        "product_id": sample_bracket.product_id,
        "side": "LONG",
        "number_of_contracts": "5",  # grew from 2 to 5 -- normally would fire WARNING
    }
    detector._check_for_addon(broker_pos, sample_bracket)
    # Nothing recorded in _addon_warned_ids because diverged short-circuits
    assert sample_bracket.product_id not in detector._addon_warned_ids


# ---------------------------------------------------------------------------
# S2 (GUARDIAN-35) Verified-close journal attribution
# ---------------------------------------------------------------------------


class TestPendingSoftStopResolution:
    """S2 (GUARDIAN-35): position_detector._check_bracket_orders is the
    attribution point for soft-stop closes. When the market order is
    submitted, ratchet_manager parks the bracket in soft_stop_pending=True.
    Only on the next health-check cycle -- when get_position() returns
    None -- do we compute realized_pnl and journal as "soft_stop".

    Motivation: the 04-22 SLR incident recorded realized_pnl=-115.99
    against a phantom LONG because market-order-submit was treated as
    proof-of-close. These tests exercise the verified-flat gate that
    would have stopped that false attribution.
    """

    @pytest.mark.asyncio
    async def test_verified_flat_journals_soft_stop(
        self, detector, mock_client, tracker, sample_bracket
    ):
        """Pending flag + position flat on broker -> journal soft_stop."""
        sample_bracket.soft_stop_pending = True
        sample_bracket.soft_stop_order_id = "market-order-abc"
        sample_bracket.current_bid = 67.70
        sample_bracket.current_ask = 67.80
        sample_bracket.current_price = 67.75
        tracker.add_position(sample_bracket)

        mock_client.get_position = AsyncMock(return_value=None)
        # get_order for the market fill returns a filled price
        mock_client.get_order = AsyncMock(
            return_value={"status": "FILLED", "average_filled_price": "67.70"}
        )
        mock_client.cancel_order = AsyncMock(return_value=True)

        await detector.check_order_health()

        trades = detector.completed_trades
        assert len(trades) == 1
        assert trades[0].close_reason == "soft_stop"
        # LONG exit at 67.70, entry 68.00, 30 ticks adverse @ $1/tick * 1 = -30.00
        assert trades[0].realized_pnl == pytest.approx(-30.00)

    @pytest.mark.asyncio
    async def test_verified_flat_uses_order_fill_price_over_current_price(
        self, detector, mock_client, tracker, sample_bracket
    ):
        """When get_order returns average_filled_price, use it -- more
        accurate than the last-known tick price which may have moved."""
        sample_bracket.soft_stop_pending = True
        sample_bracket.soft_stop_order_id = "market-order-abc"
        # Current bid is stale; actual fill came in lower
        sample_bracket.current_bid = 67.90
        sample_bracket.current_ask = 67.95
        sample_bracket.current_price = 67.92
        tracker.add_position(sample_bracket)

        mock_client.get_position = AsyncMock(return_value=None)
        mock_client.get_order = AsyncMock(
            return_value={"status": "FILLED", "average_filled_price": "67.50"}
        )
        mock_client.cancel_order = AsyncMock(return_value=True)

        await detector.check_order_health()

        trades = detector.completed_trades
        # (67.50 - 68.00) / 0.01 * $1.00 * 1 = -50.00
        assert trades[0].realized_pnl == pytest.approx(-50.00)

    @pytest.mark.asyncio
    async def test_verified_flat_falls_back_to_current_price_when_order_unavailable(
        self, detector, mock_client, tracker, sample_bracket
    ):
        """If get_order fails or returns no fill price, fall back to
        current_bid (LONG) / current_ask (SHORT) -- best available estimate."""
        sample_bracket.soft_stop_pending = True
        sample_bracket.soft_stop_order_id = "market-order-abc"
        sample_bracket.current_bid = 67.80
        sample_bracket.current_ask = 67.85
        sample_bracket.current_price = 67.82
        tracker.add_position(sample_bracket)

        mock_client.get_position = AsyncMock(return_value=None)
        mock_client.get_order = AsyncMock(side_effect=CoinbaseAPIError(500, "error"))
        mock_client.cancel_order = AsyncMock(return_value=True)

        await detector.check_order_health()

        trades = detector.completed_trades
        # Falls back to current_bid=67.80, (67.80-68.00)*100*1 = -20.00
        assert trades[0].realized_pnl == pytest.approx(-20.00)
        assert trades[0].close_reason == "soft_stop"

    @pytest.mark.asyncio
    async def test_not_flat_defers_journal(self, detector, mock_client, tracker, sample_bracket):
        """Pending soft stop, broker still reports position -> do NOT
        journal. Keep pending flag set, wait for next cycle. This is the
        exact guard that would have caught the 04-22 SLR phantom-LONG
        attribution: broker still reports SHORT, so no soft_stop journal
        gets written against the (phantom) LONG."""
        sample_bracket.soft_stop_pending = True
        sample_bracket.soft_stop_order_id = "market-order-abc"
        tracker.add_position(sample_bracket)

        # Broker still reports a position (market order hasn't fully filled,
        # or this was a reconciliation gap scenario)
        mock_client.get_position = AsyncMock(
            return_value={
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "number_of_contracts": "1",
            }
        )

        await detector.check_order_health()

        # No journal entry yet
        assert len(detector.completed_trades) == 0
        # Bracket still in tracker, pending flag preserved
        bracket = tracker.get_position("CL-28MAR26-CDE")
        assert bracket is not None
        assert bracket.soft_stop_pending is True
        assert bracket.soft_stop_order_id == "market-order-abc"
        assert bracket.close_reason is None

    @pytest.mark.asyncio
    async def test_not_flat_does_not_re_place_tp_sl_orders(
        self, mock_client, tracker, coinbase_config, sample_bracket
    ):
        """Pending soft stop with non-flat position must not race new
        TP/SL orders into a closing position. ratchet_manager already
        cancelled them; the next health-check pass must not re-place."""
        sample_bracket.soft_stop_pending = True
        sample_bracket.soft_stop_order_id = "market-order-abc"
        # Orders were cancelled by ratchet_manager before submit
        sample_bracket.tp_order_id = None
        sample_bracket.sl_order_id = None
        tracker.add_position(sample_bracket)

        mock_client.get_position = AsyncMock(
            return_value={
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
                "number_of_contracts": "1",
            }
        )
        detector = PositionDetector(
            client=mock_client,
            tracker=tracker,
            config=coinbase_config,
        )

        await detector.check_order_health()

        # Must not have placed new TP/SL orders
        mock_client.create_limit_order.assert_not_awaited()
        mock_client.create_stop_limit_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_verified_flat_accumulates_prior_ladder_pnl(
        self, detector, mock_client, tracker, sample_bracket
    ):
        """Prior TP-ladder rung fills accumulated realized_pnl before the
        soft stop fired. Verified-flat attribution must ADD remaining-qty
        P&L, not overwrite."""
        sample_bracket.soft_stop_pending = True
        sample_bracket.soft_stop_order_id = "market-order-abc"
        sample_bracket.realized_pnl = 25.0  # prior ladder fill P&L
        sample_bracket.current_bid = 67.70
        sample_bracket.current_ask = 67.80
        sample_bracket.current_price = 67.75
        tracker.add_position(sample_bracket)

        mock_client.get_position = AsyncMock(return_value=None)
        mock_client.get_order = AsyncMock(
            return_value={"status": "FILLED", "average_filled_price": "67.70"}
        )
        mock_client.cancel_order = AsyncMock(return_value=True)

        await detector.check_order_health()

        trades = detector.completed_trades
        # 25.0 prior + (-30.00 remaining) = -5.00
        assert trades[0].realized_pnl == pytest.approx(-5.00)

    @pytest.mark.asyncio
    async def test_verified_flat_short_uses_ask_fallback(
        self, detector, mock_client, tracker, short_bracket
    ):
        """SHORT side falls back to current_ask (the executable buy-to-cover
        price) when the market order fill price is unavailable."""
        short_bracket.soft_stop_pending = True
        short_bracket.soft_stop_order_id = "market-order-abc"
        short_bracket.current_bid = 68.15
        short_bracket.current_ask = 68.20
        short_bracket.current_price = 68.17
        tracker.add_position(short_bracket)

        mock_client.get_position = AsyncMock(return_value=None)
        mock_client.get_order = AsyncMock(return_value=None)
        mock_client.cancel_order = AsyncMock(return_value=True)

        await detector.check_order_health()

        trades = detector.completed_trades
        # SHORT entry 68.00, ask 68.20: (68.00-68.20)*100*1 = -20.00
        assert trades[0].realized_pnl == pytest.approx(-20.00)
        assert trades[0].close_reason == "soft_stop"


# ---------------------------------------------------------------------------
# Order discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_orders_finds_tp_and_sl(detector, mock_client, cl_instrument):
    """Existing limit + stop-limit orders should be matched as TP and SL."""
    tp_order = {
        "order_id": "tp-existing-001",
        "side": "SELL",
        "order_configuration": {"limit_limit_gtc": {"limit_price": "69.50", "base_size": "1"}},
    }
    sl_order = {
        "order_id": "sl-existing-001",
        "side": "SELL",
        "order_configuration": {
            "stop_limit_stop_limit_gtc": {"stop_price": "67.20", "limit_price": "67.20"}
        },
    }
    mock_client.list_open_orders = AsyncMock(return_value=[tp_order, sl_order])

    tp_match, sl_match = await detector._discover_orders(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        entry_price=68.00,
    )

    assert tp_match is not None
    assert tp_match["order_id"] == "tp-existing-001"
    assert tp_match["price"] == 69.50
    assert sl_match is not None
    assert sl_match["order_id"] == "sl-existing-001"
    assert sl_match["price"] == 67.20


@pytest.mark.asyncio
async def test_discover_orders_empty(detector, mock_client, cl_instrument):
    """No matching orders found -- both should be None."""
    mock_client.list_open_orders = AsyncMock(return_value=[])

    tp_match, sl_match = await detector._discover_orders(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        entry_price=68.00,
    )

    assert tp_match is None
    assert sl_match is None


# ---------------------------------------------------------------------------
# Instrument resolution
# ---------------------------------------------------------------------------


def test_resolve_instrument_prefix_match(detector):
    """'CL-28MAR26-CDE' should resolve to the 'CL' instrument config."""
    instrument = detector._resolve_instrument("CL-28MAR26-CDE")

    assert instrument is not None
    assert instrument.display_name == "Micro Crude Oil"
    assert instrument.tick_size == 0.01
    assert instrument.tick_value == 1.00
    assert instrument.default_tp_ticks == 150
    assert instrument.default_sl_ticks == 80


# ---------------------------------------------------------------------------
# Side extraction
# ---------------------------------------------------------------------------


class TestExtractSide:
    """Tests for _extract_side with various Coinbase response formats."""

    def test_plain_long(self):
        assert PositionDetector._extract_side({"side": "LONG"}) == "LONG"

    def test_plain_short(self):
        assert PositionDetector._extract_side({"side": "SHORT"}) == "SHORT"

    def test_lowercase(self):
        assert PositionDetector._extract_side({"side": "long"}) == "LONG"
        assert PositionDetector._extract_side({"side": "short"}) == "SHORT"

    def test_sdk_enum_long(self):
        assert PositionDetector._extract_side({"side": "FUTURES_POSITION_SIDE_LONG"}) == "LONG"

    def test_sdk_enum_short(self):
        assert PositionDetector._extract_side({"side": "FUTURES_POSITION_SIDE_SHORT"}) == "SHORT"

    def test_negative_qty_is_short(self):
        assert PositionDetector._extract_side({"side": "", "number_of_contracts": "-2"}) == "SHORT"

    def test_no_side_field_returns_none(self):
        assert PositionDetector._extract_side({}) is None
