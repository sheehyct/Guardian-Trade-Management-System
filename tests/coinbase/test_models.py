"""Tests for Coinbase GUARDIAN data models."""

from datetime import datetime

import pytest

from guardian.coinbase.models import (
    CompletedFuturesTrade,
    RatchetBracket,
    round_to_tick,
    _decimal_places,
)


class TestRoundToTick:
    """Tests for the tick rounding utility."""

    def test_crude_oil_exact(self):
        assert round_to_tick(68.50, 0.01) == 68.50

    def test_crude_oil_round_up(self):
        assert round_to_tick(68.006, 0.01) == 68.01

    def test_crude_oil_round_down(self):
        assert round_to_tick(68.004, 0.01) == 68.00

    def test_crude_oil_midpoint(self):
        # Exact midpoint rounds up (ROUND_HALF_UP)
        assert round_to_tick(68.005, 0.01) == 68.01

    def test_gold_exact(self):
        assert round_to_tick(2045.10, 0.10) == 2045.10

    def test_gold_round(self):
        assert round_to_tick(2045.06, 0.10) == 2045.10

    def test_gold_round_down(self):
        assert round_to_tick(2045.04, 0.10) == 2045.00

    def test_silver_tick(self):
        assert round_to_tick(30.003, 0.005) == 30.005

    def test_btc_integer_tick(self):
        assert round_to_tick(65432.7, 1.0) == 65433.0

    def test_zero_tick_size_passthrough(self):
        assert round_to_tick(68.123, 0.0) == 68.123

    def test_negative_tick_size_passthrough(self):
        assert round_to_tick(68.123, -0.01) == 68.123


class TestDecimalPlaces:
    """Tests for decimal place counting."""

    def test_hundredths(self):
        assert _decimal_places(0.01) == 2

    def test_tenths(self):
        assert _decimal_places(0.10) == 1

    def test_thousandths(self):
        assert _decimal_places(0.005) == 3

    def test_integer(self):
        assert _decimal_places(1.0) == 0


class TestRatchetBracket:
    """Tests for the RatchetBracket dataclass."""

    def test_creation_defaults(self):
        b = RatchetBracket(
            product_id="CL-28MAR26-CDE",
            side="LONG",
            entry_price=68.00,
            quantity=1,
        )
        assert b.status == "detected"
        assert b.ratchet_count == 0
        assert b.breakeven_hit is False
        assert b.tp_order_id is None
        assert b.sl_order_id is None

    def test_favorable_ticks_long(self, sample_bracket):
        sample_bracket.max_favorable_price = 68.50
        assert sample_bracket.favorable_ticks() == pytest.approx(50.0, abs=0.1)

    def test_favorable_ticks_short(self, short_bracket):
        short_bracket.max_favorable_price = 67.50
        assert short_bracket.favorable_ticks() == pytest.approx(50.0, abs=0.1)

    def test_adverse_ticks_long(self, sample_bracket):
        sample_bracket.max_adverse_price = 67.60
        assert sample_bracket.adverse_ticks() == pytest.approx(40.0, abs=0.1)

    def test_adverse_ticks_short(self, short_bracket):
        short_bracket.max_adverse_price = 68.40
        assert short_bracket.adverse_ticks() == pytest.approx(40.0, abs=0.1)

    def test_unrealized_pnl_long_profit(self, sample_bracket):
        sample_bracket.current_price = 68.50
        pnl = sample_bracket.unrealized_pnl()
        assert pnl == pytest.approx(50.0)  # 50 ticks * $1.00 * 1 contract

    def test_unrealized_pnl_long_loss(self, sample_bracket):
        sample_bracket.current_price = 67.50
        pnl = sample_bracket.unrealized_pnl()
        assert pnl == pytest.approx(-50.0)

    def test_unrealized_pnl_short_profit(self, short_bracket):
        short_bracket.current_price = 67.50
        pnl = short_bracket.unrealized_pnl()
        assert pnl == pytest.approx(50.0)

    def test_unrealized_pnl_none_when_no_price(self, sample_bracket):
        sample_bracket.current_price = None
        assert sample_bracket.unrealized_pnl() is None

    def test_favorable_ticks_none_mfe(self):
        b = RatchetBracket(
            product_id="CL-28MAR26-CDE",
            side="LONG",
            entry_price=68.00,
            quantity=1,
        )
        assert b.favorable_ticks() == 0.0

    def test_serialization_round_trip(self, sample_bracket):
        d = sample_bracket.to_dict()
        restored = RatchetBracket.from_dict(d)

        assert restored.product_id == sample_bracket.product_id
        assert restored.side == sample_bracket.side
        assert restored.entry_price == sample_bracket.entry_price
        assert restored.quantity == sample_bracket.quantity
        assert restored.status == sample_bracket.status
        assert restored.ratchet_step == sample_bracket.ratchet_step
        assert restored.breakeven_hit == sample_bracket.breakeven_hit
        assert restored.tick_size == sample_bracket.tick_size

    def test_serialization_datetime_round_trip(self, sample_bracket):
        d = sample_bracket.to_dict()
        assert isinstance(d["created_at"], str)
        restored = RatchetBracket.from_dict(d)
        assert isinstance(restored.created_at, datetime)

    def test_serialization_none_datetimes(self, sample_bracket):
        sample_bracket.last_price_update = None
        sample_bracket.closed_at = None
        d = sample_bracket.to_dict()
        assert d["last_price_update"] is None
        assert d["closed_at"] is None
        restored = RatchetBracket.from_dict(d)
        assert restored.last_price_update is None
        assert restored.closed_at is None


class TestCompletedFuturesTrade:
    """Tests for completed trade journaling model."""

    def test_creation(self):
        now = datetime.now()
        trade = CompletedFuturesTrade(
            product_id="CL-28MAR26-CDE",
            side="LONG",
            entry_price=68.00,
            exit_price=69.50,
            quantity=1,
            instrument_name="Micro Crude Oil",
            realized_pnl=150.0,
            close_reason="tp_fill",
            ratchet_count=3,
            hold_duration_seconds=3600.0,
            entry_time=now,
            exit_time=now,
            max_favorable_price=69.60,
            max_adverse_price=67.80,
            final_sl_price=69.00,
            final_tp_price=69.50,
        )
        assert trade.realized_pnl == 150.0

    def test_to_dict(self):
        now = datetime.now()
        trade = CompletedFuturesTrade(
            product_id="CL-28MAR26-CDE",
            side="LONG",
            entry_price=68.00,
            exit_price=69.50,
            quantity=1,
            instrument_name="CL",
            realized_pnl=150.0,
            close_reason="tp_fill",
            ratchet_count=3,
            hold_duration_seconds=3600.0,
            entry_time=now,
            exit_time=now,
            max_favorable_price=69.60,
            max_adverse_price=67.80,
            final_sl_price=69.00,
            final_tp_price=69.50,
        )
        d = trade.to_dict()
        assert d["product_id"] == "CL-28MAR26-CDE"
        assert d["realized_pnl"] == 150.0
        assert isinstance(d["entry_time"], str)


class TestBracketTPLadderSerialization:
    """Phase 2 (GUARDIAN-28) round-trip tests for the new ladder fields."""

    def test_defaults_empty_ladder_state(self):
        b = RatchetBracket(
            product_id="GOL-27MAY26-CDE",
            side="LONG",
            entry_price=4570.0,
            quantity=4,
        )
        assert b.tp_ladder_rungs is None
        assert b.tp_ladder_orders == []
        assert b.tp_ladder_fills == []

    def test_round_trip_with_populated_ladder_state(self):
        b = RatchetBracket(
            product_id="GOL-27MAY26-CDE",
            side="LONG",
            entry_price=4570.0,
            quantity=4,
            tick_size=0.10,
            tick_value=0.10,
            tp_ladder_rungs=[
                {"ticks": 100, "qty_pct": 0.25},
                {"ticks": 300, "qty_pct": 0.75},
            ],
            tp_ladder_orders=[(0, "order-rung-0"), (1, "order-rung-1")],
            tp_ladder_fills=[
                {"rung_idx": 0, "fill_ts": "2026-04-21T14:00:00", "fill_price": 4580.0, "qty": 1},
            ],
        )
        d = b.to_dict()
        # Tuples must serialise as lists for JSON compatibility
        assert d["tp_ladder_orders"] == [[0, "order-rung-0"], [1, "order-rung-1"]]
        assert d["tp_ladder_rungs"] == [
            {"ticks": 100, "qty_pct": 0.25},
            {"ticks": 300, "qty_pct": 0.75},
        ]
        assert len(d["tp_ladder_fills"]) == 1

        restored = RatchetBracket.from_dict(d)
        # Lists deserialise back to tuples so in-memory code sees the
        # documented type
        assert restored.tp_ladder_orders == [(0, "order-rung-0"), (1, "order-rung-1")]
        assert restored.tp_ladder_rungs == b.tp_ladder_rungs
        assert restored.tp_ladder_fills == b.tp_ladder_fills

    def test_from_dict_backward_compat_missing_fields(self):
        # Older state files written before GUARDIAN-28 don't have the new
        # keys. from_dict must populate defaults without raising.
        legacy = {
            "product_id": "CL-28MAR26-CDE",
            "side": "LONG",
            "entry_price": 68.0,
            "quantity": 1,
            "tp_order_id": None,
            "tp_price": 69.5,
            "sl_order_id": None,
            "sl_price": 67.2,
            "status": "monitoring",
            "created_at": datetime.now().isoformat(),
        }
        restored = RatchetBracket.from_dict(legacy)
        assert restored.tp_ladder_rungs is None
        assert restored.tp_ladder_orders == []
        assert restored.tp_ladder_fills == []

    def test_completed_trade_round_trip_with_fills(self):
        now = datetime.now()
        trade = CompletedFuturesTrade(
            product_id="GOL-27MAY26-CDE",
            side="LONG",
            entry_price=4570.0,
            exit_price=4600.0,
            quantity=0,
            instrument_name="Nano Gold",
            realized_pnl=80.0,
            close_reason="tp_ladder_complete",
            ratchet_count=5,
            hold_duration_seconds=1800.0,
            entry_time=now,
            exit_time=now,
            max_favorable_price=4605.0,
            max_adverse_price=4565.0,
            final_sl_price=4580.0,
            final_tp_price=None,
            tick_size=0.10,
            tick_value=0.10,
            tp_ladder_fills=[
                {"rung_idx": 0, "fill_ts": now.isoformat(), "fill_price": 4580.0, "qty": 1},
                {"rung_idx": 3, "fill_ts": now.isoformat(), "fill_price": 4600.0, "qty": 3},
            ],
        )
        d = trade.to_dict()
        assert len(d["tp_ladder_fills"]) == 2

        restored = CompletedFuturesTrade.from_dict(d)
        assert len(restored.tp_ladder_fills) == 2
        assert restored.tp_ladder_fills[0]["rung_idx"] == 0
        assert restored.tp_ladder_fills[1]["qty"] == 3

    def test_completed_trade_from_dict_backward_compat(self):
        # Journals written before GUARDIAN-28 have no tp_ladder_fills key.
        now = datetime.now()
        legacy = {
            "product_id": "CL-28MAR26-CDE",
            "side": "LONG",
            "entry_price": 68.00,
            "exit_price": 69.50,
            "quantity": 1,
            "instrument_name": "CL",
            "realized_pnl": 150.0,
            "close_reason": "tp_fill",
            "ratchet_count": 3,
            "hold_duration_seconds": 3600.0,
            "entry_time": now.isoformat(),
            "exit_time": now.isoformat(),
            "max_favorable_price": 69.60,
            "max_adverse_price": 67.80,
            "final_sl_price": 69.00,
            "final_tp_price": 69.50,
        }
        restored = CompletedFuturesTrade.from_dict(legacy)
        assert restored.tp_ladder_fills == []


class TestBracketManagedQuantity:
    """S1a (GUARDIAN-33) tests for managed_quantity and
    broker_observed_quantity_at_adoption fields."""

    def test_defaults_sync_to_quantity(self):
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=77.5,
            quantity=2,
        )
        # __post_init__ should sync both new fields to `quantity` when
        # not explicitly provided.
        assert b.managed_quantity == 2
        assert b.broker_observed_quantity_at_adoption == 2

    def test_explicit_managed_quantity_preserved(self):
        # S1b scenario: user configures long_term_hold=2 on a 5c position.
        # Adoption sets managed_quantity=3 and broker_observed=5.
        b = RatchetBracket(
            product_id="GOL-27MAY26-CDE",
            side="LONG",
            entry_price=4570.0,
            quantity=5,
            managed_quantity=3,
            broker_observed_quantity_at_adoption=5,
        )
        assert b.managed_quantity == 3
        assert b.broker_observed_quantity_at_adoption == 5
        # `quantity` is unchanged -- it still records what the broker
        # showed at adoption. Close-path math uses managed_quantity.
        assert b.quantity == 5

    def test_partial_explicit_other_defaults(self):
        # Only managed_quantity provided; broker_observed defaults via
        # __post_init__ to quantity.
        b = RatchetBracket(
            product_id="BIP-20DEC30-CDE",
            side="SHORT",
            entry_price=103500.0,
            quantity=2,
            managed_quantity=1,
        )
        assert b.managed_quantity == 1
        assert b.broker_observed_quantity_at_adoption == 2

    def test_serialization_includes_new_fields(self):
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="SHORT",
            entry_price=77.5,
            quantity=5,
            managed_quantity=3,
            broker_observed_quantity_at_adoption=5,
        )
        d = b.to_dict()
        assert d["managed_quantity"] == 3
        assert d["broker_observed_quantity_at_adoption"] == 5

    def test_round_trip_preserves_managed_quantity(self):
        original = RatchetBracket(
            product_id="GOL-27MAY26-CDE",
            side="LONG",
            entry_price=4570.0,
            quantity=5,
            managed_quantity=3,
            broker_observed_quantity_at_adoption=5,
        )
        restored = RatchetBracket.from_dict(original.to_dict())
        assert restored.managed_quantity == 3
        assert restored.broker_observed_quantity_at_adoption == 5
        assert restored.quantity == 5

    def test_from_dict_backward_compat_missing_fields(self):
        # Pre-S1a state files don't carry the new keys. from_dict must
        # default them to `quantity` via __post_init__.
        legacy = {
            "product_id": "SLR-28APR26-CDE",
            "side": "LONG",
            "entry_price": 78.015,
            "quantity": 2,
            "status": "monitoring",
            "created_at": datetime.now().isoformat(),
        }
        restored = RatchetBracket.from_dict(legacy)
        assert restored.managed_quantity == 2
        assert restored.broker_observed_quantity_at_adoption == 2

    def test_from_dict_null_fields_default_to_quantity(self):
        # Explicitly-null in the JSON blob (e.g. serialized pre-init)
        # should also default via __post_init__.
        data = {
            "product_id": "SLR-28APR26-CDE",
            "side": "LONG",
            "entry_price": 78.015,
            "quantity": 2,
            "managed_quantity": None,
            "broker_observed_quantity_at_adoption": None,
            "status": "monitoring",
            "created_at": datetime.now().isoformat(),
        }
        restored = RatchetBracket.from_dict(data)
        assert restored.managed_quantity == 2
        assert restored.broker_observed_quantity_at_adoption == 2


class TestBracketSoftStopPending:
    """S2 (GUARDIAN-35) tests for soft_stop_pending + soft_stop_order_id fields.

    Motivation: the 04-22 SLR incident wrote realized_pnl=-115.99 against a
    phantom LONG while the real broker state was SHORT. S2 defers
    close_reason / realized_pnl until the next health check confirms the
    broker position is flat. These fields capture the "submitted, awaiting
    verified flat" state in between.
    """

    def test_defaults_not_pending(self):
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
        )
        assert b.soft_stop_pending is False
        assert b.soft_stop_order_id is None

    def test_explicit_pending_preserved(self):
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
            soft_stop_pending=True,
            soft_stop_order_id="order-abc-123",
        )
        assert b.soft_stop_pending is True
        assert b.soft_stop_order_id == "order-abc-123"

    def test_serialization_includes_new_fields(self):
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
            soft_stop_pending=True,
            soft_stop_order_id="order-abc-123",
        )
        d = b.to_dict()
        assert d["soft_stop_pending"] is True
        assert d["soft_stop_order_id"] == "order-abc-123"

    def test_round_trip_preserves_pending_state(self):
        original = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
            soft_stop_pending=True,
            soft_stop_order_id="order-abc-123",
        )
        restored = RatchetBracket.from_dict(original.to_dict())
        assert restored.soft_stop_pending is True
        assert restored.soft_stop_order_id == "order-abc-123"

    def test_from_dict_backward_compat_missing_fields(self):
        # Pre-S2 state files don't carry these keys. from_dict must default
        # them to (False, None) without raising.
        legacy = {
            "product_id": "SLR-28APR26-CDE",
            "side": "LONG",
            "entry_price": 78.015,
            "quantity": 2,
            "status": "monitoring",
            "created_at": datetime.now().isoformat(),
        }
        restored = RatchetBracket.from_dict(legacy)
        assert restored.soft_stop_pending is False
        assert restored.soft_stop_order_id is None


class TestBracketDivergedState:
    """S3 (GUARDIAN-35) tests for diverged_at + diverged_reason fields.

    When per-scan reconciliation finds that a bracket's broker counterpart
    violates the S1a invariant (side mismatch or broker_qty < managed_qty),
    position_detector transitions the bracket to status="diverged" and
    populates these metadata fields. ratchet_manager.evaluate() naturally
    filters on status in (monitoring/adjusting), so divergence halts all
    ratchet activity. The bracket stays in the tracker so the S1a startup
    menu can surface it on next restart for operator resolution.
    """

    def test_defaults_not_diverged(self):
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
        )
        assert b.diverged_at is None
        assert b.diverged_reason is None

    def test_explicit_diverged_fields_preserved(self):
        now = datetime.now()
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
            status="diverged",
            diverged_at=now,
            diverged_reason="side diverges (LONG tracked, SHORT on broker)",
        )
        assert b.status == "diverged"
        assert b.diverged_at == now
        assert b.diverged_reason == "side diverges (LONG tracked, SHORT on broker)"

    def test_serialization_includes_diverged_fields(self):
        now = datetime(2026, 4, 22, 19, 12, 0)
        b = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
            status="diverged",
            diverged_at=now,
            diverged_reason="quantity too low (1 on broker < 2 managed)",
        )
        d = b.to_dict()
        assert d["status"] == "diverged"
        assert d["diverged_at"] == now.isoformat()
        assert d["diverged_reason"] == "quantity too low (1 on broker < 2 managed)"

    def test_round_trip_preserves_diverged_state(self):
        now = datetime(2026, 4, 22, 19, 12, 0)
        original = RatchetBracket(
            product_id="SLR-28APR26-CDE",
            side="LONG",
            entry_price=78.015,
            quantity=2,
            status="diverged",
            diverged_at=now,
            diverged_reason="side diverges (LONG tracked, SHORT on broker)",
        )
        restored = RatchetBracket.from_dict(original.to_dict())
        assert restored.status == "diverged"
        assert restored.diverged_at == now
        assert restored.diverged_reason == "side diverges (LONG tracked, SHORT on broker)"

    def test_from_dict_backward_compat_missing_fields(self):
        # Pre-S3 state files don't carry diverged_* keys. from_dict must
        # default them to None without raising.
        legacy = {
            "product_id": "SLR-28APR26-CDE",
            "side": "LONG",
            "entry_price": 78.015,
            "quantity": 2,
            "status": "monitoring",
            "created_at": datetime.now().isoformat(),
        }
        restored = RatchetBracket.from_dict(legacy)
        assert restored.diverged_at is None
        assert restored.diverged_reason is None
