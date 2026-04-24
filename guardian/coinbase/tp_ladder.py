"""
Take-profit scale-out ladder (Phase 2, GUARDIAN-27).

Replaces the legacy ``extend_tp`` / ``tp_extension_ratio`` cancel-replace
mechanism with a ladder of resting limit orders that stay on the book and
fill opportunistically. The ladder captures rip-through profit that a
single trailing TP would miss while a ratcheting soft stop simultaneously
protects the floor.

This module is intentionally **pure logic** -- no Coinbase client, no
persistence, no asyncio. The ratchet manager (Session 2) wires the
``PlannedRung`` list returned by :meth:`TPLadder.plan` into real order
placement; tests exercise the arithmetic without brokerage mocks.

Allocation policy:

    floor(total_qty * qty_pct) per rung, remainder added to the farthest
    rung. Returning only rungs with qty > 0 collapses naturally for small
    positions (qty=1 with a 4-rung ladder produces a single farthest-rung
    order).

The farthest-rung remainder placement is deliberate: any fractional qty
that cannot be split evenly stays with the position that rides the full
move, expressing "let winners run" mechanically rather than editorially.

-------------------------------------------------------------------------
NOTE (GUARDIAN-27, Phase 2 session 1) -- FCM margin / reduce-only gap:

Coinbase FCM futures reject the ``reduce_only`` flag (COINBASE_QUIRKS.md
entry 2), so each ladder rung is a standalone limit order. If the
position closes (soft stop, manual flatten, disaster stop) while a rung
is still resting, a subsequent fill on that rung would OPEN a position
in the opposite direction. Session 2 integration MUST cancel all rungs
synchronously before any position-closing action.

Separately, FCM margin treatment of multiple simultaneous resting limits
is not documented. The legacy ``extend_tp`` replacement path already hit
``INSUFFICIENT_FUNDS`` under margin pressure (COINBASE_QUIRKS.md entry 4);
placing 3-5 rungs at once is strictly more pressure. Session 2 will:

  - Place rungs sequentially and tolerate per-rung INSUFFICIENT_FUNDS
    without aborting previously-placed rungs.
  - Log ``get_futures_balance_summary()`` before/after each placement so
    we empirically characterise per-instrument margin draw on live data.

Live behaviour may require reducing ladder depth, widening rung spacing,
or per-instrument caps. This implementation may need revision once we
observe actual FCM margin behaviour against a real multi-rung placement.
-------------------------------------------------------------------------
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from guardian.coinbase.config import TPLadderRung
from guardian.coinbase.models import round_to_tick

logger = logging.getLogger("guardian.coinbase.tp_ladder")

_PCT_SUM_EPSILON = 1e-6


@dataclass(frozen=True)
class PlannedRung:
    """Concrete ladder rung materialized for a specific position."""

    rung_idx: int
    price: float
    qty: int


class TPLadder:
    """Compute resting-limit placements for a take-profit scale-out ladder.

    Usage::

        ladder = TPLadder(rungs, tick_size=0.10)
        planned = ladder.plan(entry_price=4570.0, side="LONG", total_qty=4)
        # [PlannedRung(0, 4580.0, 1), PlannedRung(1, 4585.0, 1), ...]

    ``plan`` returns an empty list for ``total_qty <= 0``. Rungs whose
    allocated qty floors to zero (and that do not receive the remainder)
    are omitted from the result.
    """

    def __init__(self, rungs: list[TPLadderRung], tick_size: float) -> None:
        if not rungs:
            raise ValueError("TPLadder requires at least one rung")
        if tick_size <= 0:
            raise ValueError("tick_size must be positive")

        pct_sum = sum(r.qty_pct for r in rungs)
        if abs(pct_sum - 1.0) > _PCT_SUM_EPSILON:
            raise ValueError(f"qty_pct values must sum to 1.0 (got {pct_sum:.6f})")

        # Sort by ticks so the farthest rung is always self._sorted[-1].
        # Preserve the caller's original index alongside the sorted offset
        # so PlannedRung.rung_idx carries the config-level identity.
        self._sorted: list[tuple[int, TPLadderRung]] = sorted(
            enumerate(rungs), key=lambda pair: pair[1].ticks
        )
        self._tick_size = tick_size

    def plan(
        self,
        entry_price: float,
        side: Literal["LONG", "SHORT"],
        total_qty: int,
    ) -> list[PlannedRung]:
        """Materialize the ladder for a concrete position.

        Returns only rungs whose allocated qty > 0. The farthest rung
        (largest ``ticks``) receives any remainder from floor-division.
        """
        if total_qty <= 0:
            return []
        if side not in ("LONG", "SHORT"):
            raise ValueError(f"side must be 'LONG' or 'SHORT', got {side!r}")

        allocations = [int(total_qty * rung.qty_pct) for _, rung in self._sorted]
        remainder = total_qty - sum(allocations)
        if remainder > 0:
            allocations[-1] += remainder

        planned: list[PlannedRung] = []
        for (orig_idx, rung), qty in zip(self._sorted, allocations):
            if qty <= 0:
                continue
            offset = rung.ticks * self._tick_size
            raw = entry_price + offset if side == "LONG" else entry_price - offset
            price = round_to_tick(raw, self._tick_size)
            planned.append(PlannedRung(rung_idx=orig_idx, price=price, qty=qty))

        return planned
