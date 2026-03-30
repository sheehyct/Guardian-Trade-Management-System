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
            product_id="CL-28MAR26-CDE", side="LONG",
            entry_price=68.00, quantity=1,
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
            product_id="CL-28MAR26-CDE", side="LONG",
            entry_price=68.00, quantity=1,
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
            product_id="CL-28MAR26-CDE", side="LONG",
            entry_price=68.00, exit_price=69.50, quantity=1,
            instrument_name="CL", realized_pnl=150.0,
            close_reason="tp_fill", ratchet_count=3,
            hold_duration_seconds=3600.0, entry_time=now, exit_time=now,
            max_favorable_price=69.60, max_adverse_price=67.80,
            final_sl_price=69.00, final_tp_price=69.50,
        )
        d = trade.to_dict()
        assert d["product_id"] == "CL-28MAR26-CDE"
        assert d["realized_pnl"] == 150.0
        assert isinstance(d["entry_time"], str)
