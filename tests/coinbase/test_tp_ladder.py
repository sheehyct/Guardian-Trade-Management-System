"""Unit tests for the TP scale-out ladder (Phase 2, GUARDIAN-27)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from guardian.coinbase.config import RatchetParams, TPLadderRung
from guardian.coinbase.tp_ladder import PlannedRung, TPLadder


def _equal_quartile_rungs() -> list[TPLadderRung]:
    return [
        TPLadderRung(ticks=100, qty_pct=0.25),
        TPLadderRung(ticks=150, qty_pct=0.25),
        TPLadderRung(ticks=200, qty_pct=0.25),
        TPLadderRung(ticks=300, qty_pct=0.25),
    ]


# --- TPLadderRung validators ---


class TestTPLadderRung:
    def test_valid_rung_constructs(self):
        rung = TPLadderRung(ticks=100, qty_pct=0.25)
        assert rung.ticks == 100
        assert rung.qty_pct == 0.25

    def test_ticks_must_be_positive(self):
        with pytest.raises(ValidationError, match="ticks must be positive"):
            TPLadderRung(ticks=0, qty_pct=0.25)
        with pytest.raises(ValidationError, match="ticks must be positive"):
            TPLadderRung(ticks=-10, qty_pct=0.25)

    def test_qty_pct_must_be_in_valid_range(self):
        with pytest.raises(ValidationError, match=r"qty_pct must be in"):
            TPLadderRung(ticks=100, qty_pct=0.0)
        with pytest.raises(ValidationError, match=r"qty_pct must be in"):
            TPLadderRung(ticks=100, qty_pct=1.1)
        with pytest.raises(ValidationError, match=r"qty_pct must be in"):
            TPLadderRung(ticks=100, qty_pct=-0.1)
        # 1.0 is allowed (single-rung ladder)
        assert TPLadderRung(ticks=100, qty_pct=1.0).qty_pct == 1.0


# --- TPLadder construction ---


class TestTPLadderConstruction:
    def test_empty_rungs_rejected(self):
        with pytest.raises(ValueError, match="at least one rung"):
            TPLadder([], tick_size=0.10)

    def test_non_positive_tick_size_rejected(self):
        rungs = [TPLadderRung(ticks=100, qty_pct=1.0)]
        with pytest.raises(ValueError, match="tick_size must be positive"):
            TPLadder(rungs, tick_size=0)
        with pytest.raises(ValueError, match="tick_size must be positive"):
            TPLadder(rungs, tick_size=-0.10)

    def test_pct_sum_exactly_one_accepted(self):
        TPLadder(_equal_quartile_rungs(), tick_size=0.10)  # 4 * 0.25 = 1.0

    def test_pct_sum_not_equal_one_rejected(self):
        bad = [
            TPLadderRung(ticks=100, qty_pct=0.5),
            TPLadderRung(ticks=200, qty_pct=0.3),
        ]
        with pytest.raises(ValueError, match="qty_pct values must sum to 1.0"):
            TPLadder(bad, tick_size=0.10)

    def test_pct_sum_within_epsilon_accepted(self):
        # Floating-point noise at 1e-7 should pass
        rungs = [
            TPLadderRung(ticks=100, qty_pct=0.1 + 0.2),  # 0.30000000000000004
            TPLadderRung(ticks=200, qty_pct=0.7),
        ]
        TPLadder(rungs, tick_size=0.10)

    def test_single_rung_ladder_works(self):
        rungs = [TPLadderRung(ticks=100, qty_pct=1.0)]
        ladder = TPLadder(rungs, tick_size=0.10)
        assert ladder.plan(entry_price=100.0, side="LONG", total_qty=5) == [
            PlannedRung(rung_idx=0, price=110.0, qty=5)
        ]


# --- TPLadder.plan ---


class TestTPLadderPlan:
    def test_invalid_side_rejected(self):
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        with pytest.raises(ValueError, match="side must be"):
            ladder.plan(entry_price=100.0, side="BOTH", total_qty=4)  # type: ignore[arg-type]

    @pytest.mark.parametrize("qty", [0, -1, -100])
    def test_non_positive_qty_returns_empty(self, qty):
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        assert ladder.plan(entry_price=100.0, side="LONG", total_qty=qty) == []

    def test_long_direction_prices_above_entry(self):
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=4)
        prices = [p.price for p in planned]
        assert prices == [4580.0, 4585.0, 4590.0, 4600.0]
        assert all(p > 4570.0 for p in prices)
        # Monotonically increasing (sorted by ticks ascending)
        assert prices == sorted(prices)

    def test_short_direction_prices_below_entry(self):
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="SHORT", total_qty=4)
        prices = [p.price for p in planned]
        assert prices == [4560.0, 4555.0, 4550.0, 4540.0]
        assert all(p < 4570.0 for p in prices)
        # Monotonically decreasing (farther rungs = lower prices for SHORT)
        assert prices == sorted(prices, reverse=True)

    def test_equal_split_even_qty(self):
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=4)
        assert [p.qty for p in planned] == [1, 1, 1, 1]

    def test_remainder_goes_to_farthest_rung(self):
        # qty=7, 4 equal rungs: floor(7*0.25)=1 per rung, remainder 3 -> last
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=7)
        assert [p.qty for p in planned] == [1, 1, 1, 4]
        assert planned[-1].rung_idx == 3  # farthest rung
        assert planned[-1].price == 4600.0  # entry + 300 ticks * 0.10

    def test_qty_one_collapses_to_farthest_rung(self):
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=1)
        assert len(planned) == 1
        assert planned[0].qty == 1
        assert planned[0].rung_idx == 3
        assert planned[0].price == 4600.0

    def test_qty_two_allocates_to_farthest_two(self):
        # qty=2, 4 equal rungs: floor(2*0.25)=0 per rung, remainder 2 -> last rung
        # Result: only the farthest rung has qty (2), others are skipped
        ladder = TPLadder(_equal_quartile_rungs(), tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=2)
        assert len(planned) == 1  # zero-qty rungs omitted
        assert planned[0].rung_idx == 3
        assert planned[0].qty == 2

    def test_unequal_ladder_respects_pct_weights(self):
        rungs = [
            TPLadderRung(ticks=100, qty_pct=0.5),
            TPLadderRung(ticks=200, qty_pct=0.3),
            TPLadderRung(ticks=300, qty_pct=0.2),
        ]
        ladder = TPLadder(rungs, tick_size=1.0)
        planned = ladder.plan(entry_price=1000.0, side="LONG", total_qty=10)
        assert [p.qty for p in planned] == [5, 3, 2]
        assert [p.price for p in planned] == [1100.0, 1200.0, 1300.0]

    def test_unsorted_config_is_sorted_by_ticks_but_rung_idx_preserved(self):
        # Caller passes rungs out of order. Sort by ticks for placement, but
        # keep the original rung_idx in PlannedRung so journaling references
        # the config ordering.
        rungs = [
            TPLadderRung(ticks=300, qty_pct=0.25),  # config idx 0
            TPLadderRung(ticks=100, qty_pct=0.25),  # config idx 1
            TPLadderRung(ticks=200, qty_pct=0.25),  # config idx 2
            TPLadderRung(ticks=150, qty_pct=0.25),  # config idx 3
        ]
        ladder = TPLadder(rungs, tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=4)
        # Returned in ticks-ascending order (closest to farthest)
        assert [p.price for p in planned] == [4580.0, 4585.0, 4590.0, 4600.0]
        # But rung_idx points back to config position
        assert [p.rung_idx for p in planned] == [1, 3, 2, 0]

    def test_tick_rounding(self):
        # entry not on tick boundary + fractional tick offset must round
        rungs = [TPLadderRung(ticks=7, qty_pct=1.0)]
        ladder = TPLadder(rungs, tick_size=0.005)  # SLR-style
        planned = ladder.plan(entry_price=76.485, side="LONG", total_qty=4)
        # 76.485 + 7 * 0.005 = 76.520
        assert planned[0].price == 76.52

    def test_no_side_effect_on_rung_list(self):
        rungs = _equal_quartile_rungs()
        snapshot = [(r.ticks, r.qty_pct) for r in rungs]
        ladder = TPLadder(rungs, tick_size=0.10)
        ladder.plan(entry_price=100.0, side="LONG", total_qty=100)
        assert [(r.ticks, r.qty_pct) for r in rungs] == snapshot


# --- RatchetParams integration ---


class TestRatchetParamsTPLadder:
    def _valid_ratchet_kwargs(self) -> dict:
        return dict(
            ratchet_step=30,
            sl_trail_ratio=0.6,
            breakeven_threshold=80,
            breakeven_buffer=60,
        )

    def test_tp_ladder_default_none(self):
        params = RatchetParams(**self._valid_ratchet_kwargs())
        assert params.tp_ladder is None

    def test_valid_tp_ladder_accepted(self):
        params = RatchetParams(
            **self._valid_ratchet_kwargs(),
            tp_ladder=_equal_quartile_rungs(),
        )
        assert params.tp_ladder is not None
        assert len(params.tp_ladder) == 4

    def test_tp_ladder_sum_must_be_one(self):
        with pytest.raises(ValidationError, match="qty_pct values must sum to 1.0"):
            RatchetParams(
                **self._valid_ratchet_kwargs(),
                tp_ladder=[
                    TPLadderRung(ticks=100, qty_pct=0.5),
                    TPLadderRung(ticks=200, qty_pct=0.3),
                ],
            )

    def test_tp_ladder_empty_list_rejected(self):
        with pytest.raises(ValidationError, match="at least one rung"):
            RatchetParams(
                **self._valid_ratchet_kwargs(),
                tp_ladder=[],
            )

    def test_tp_ladder_loadable_from_dict_like_yaml(self):
        # Simulates what _load_instruments does: dict -> RatchetParams
        raw = {
            **self._valid_ratchet_kwargs(),
            "tp_ladder": [
                {"ticks": 100, "qty_pct": 0.25},
                {"ticks": 150, "qty_pct": 0.25},
                {"ticks": 200, "qty_pct": 0.25},
                {"ticks": 300, "qty_pct": 0.25},
            ],
        }
        params = RatchetParams(**raw)
        assert params.tp_ladder is not None
        assert all(isinstance(r, TPLadderRung) for r in params.tp_ladder)
