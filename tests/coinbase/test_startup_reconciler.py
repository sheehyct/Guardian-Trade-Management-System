"""Tests for S1a startup reconciliation (GUARDIAN-33).

Covers each classification branch (matching, mismatched, tracker_only,
broker_only) plus the S1a invariant `broker_qty >= managed_quantity`
that supports S1b's long_term_hold pattern.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.startup_reconciler import (
    PositionView,
    ReconciliationReport,
    _classify_mismatch,
    detect_mismatches,
    reconcile,
)


def _bracket(
    product_id: str,
    side: str,
    quantity: int,
    entry_price: float = 100.0,
    managed_quantity: int | None = None,
    status: str = "monitoring",
) -> RatchetBracket:
    """Build a RatchetBracket suitable for reconciler tests."""
    return RatchetBracket(
        product_id=product_id,
        side=side,
        entry_price=entry_price,
        quantity=quantity,
        managed_quantity=managed_quantity,
        status=status,
    )


def _broker_pos(
    product_id: str,
    side: str,
    quantity: int,
    entry_price: float = 100.0,
) -> dict:
    """Mimic the dict shape returned by CoinbaseClient.list_positions()."""
    return {
        "product_id": product_id,
        "side": side,
        "number_of_contracts": str(quantity),
        "avg_entry_price": f"{entry_price}",
    }


def _make_tracker(brackets: list[RatchetBracket]) -> MagicMock:
    tracker = MagicMock()
    tracker.get_active_positions.return_value = list(brackets)
    return tracker


def _make_client(positions: list[dict]) -> MagicMock:
    client = MagicMock()
    client.list_positions = AsyncMock(return_value=list(positions))
    return client


class TestClassifyMismatch:
    def test_matching_side_and_qty(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2)
        assert _classify_mismatch(b, "LONG", 2) is None

    def test_matching_broker_larger(self):
        # S1b scenario: managed_quantity=3, broker=5. Invariant is
        # broker_qty >= managed_quantity, so this is NOT a divergence.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 5, managed_quantity=3)
        assert _classify_mismatch(b, "LONG", 5) is None

    def test_side_diverges_long_vs_short(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2)
        reason = _classify_mismatch(b, "SHORT", 2)
        assert reason is not None
        assert "side diverges" in reason
        assert "LONG" in reason and "SHORT" in reason

    def test_quantity_too_low(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2)
        reason = _classify_mismatch(b, "LONG", 1)
        assert reason is not None
        assert "quantity too low" in reason
        assert "1" in reason and "2" in reason

    def test_both_side_and_qty_diverge(self):
        # The 04-22 SLR incident shape: tracker says LONG 2c, broker SHORT 1c.
        b = _bracket("SLR-28APR26-CDE", "LONG", 2)
        reason = _classify_mismatch(b, "SHORT", 1)
        assert reason is not None
        assert "side diverges" in reason
        assert "quantity too low" in reason

    def test_none_broker_side(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2)
        reason = _classify_mismatch(b, None, 2)
        assert reason is not None
        assert "cannot determine broker side" in reason

    def test_none_broker_quantity(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2)
        reason = _classify_mismatch(b, "LONG", None)
        assert reason is not None
        assert "cannot determine broker quantity" in reason

    def test_managed_quantity_fallback_to_quantity(self):
        # Explicit managed_quantity=None (pre-S1a backward compat) should
        # fall back to `quantity`. Covered by __post_init__ but this locks
        # in the reconciler's behavior explicitly.
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, managed_quantity=None)
        # __post_init__ syncs managed_quantity to 2
        assert b.managed_quantity == 2
        # Invariant: broker_qty >= 2
        assert _classify_mismatch(b, "LONG", 2) is None
        assert _classify_mismatch(b, "LONG", 1) is not None


class TestReconciliationReport:
    def test_empty_report(self):
        rpt = ReconciliationReport()
        assert rpt.views == []
        assert rpt.has_any_mismatch is False
        assert rpt.has_any_tracker_only is False
        assert rpt.has_any_broker_only is False
        assert rpt.needs_human is False

    def test_needs_human_on_mismatch(self):
        v = PositionView(
            product_id="X",
            classification="mismatched",
            tracker_bracket=_bracket("X", "LONG", 1),
            broker_side="SHORT",
            broker_quantity=1,
            broker_entry_price=100.0,
            mismatch_reason="side diverges",
        )
        rpt = ReconciliationReport(views=[v])
        assert rpt.has_any_mismatch is True
        assert rpt.needs_human is True

    def test_needs_human_on_tracker_only(self):
        v = PositionView(
            product_id="X",
            classification="tracker_only",
            tracker_bracket=_bracket("X", "LONG", 1),
            broker_side=None,
            broker_quantity=None,
            broker_entry_price=None,
        )
        rpt = ReconciliationReport(views=[v])
        assert rpt.has_any_tracker_only is True
        assert rpt.needs_human is True

    def test_needs_human_on_broker_only(self):
        v = PositionView(
            product_id="X",
            classification="broker_only",
            tracker_bracket=None,
            broker_side="LONG",
            broker_quantity=1,
            broker_entry_price=100.0,
        )
        rpt = ReconciliationReport(views=[v])
        assert rpt.has_any_broker_only is True
        assert rpt.needs_human is True

    def test_matching_does_not_need_human(self):
        v = PositionView(
            product_id="X",
            classification="matching",
            tracker_bracket=_bracket("X", "LONG", 1),
            broker_side="LONG",
            broker_quantity=1,
            broker_entry_price=100.0,
        )
        rpt = ReconciliationReport(views=[v])
        assert rpt.needs_human is False

    def test_views_by_classification(self):
        matching = PositionView(
            product_id="A",
            classification="matching",
            tracker_bracket=_bracket("A", "LONG", 1),
            broker_side="LONG",
            broker_quantity=1,
            broker_entry_price=100.0,
        )
        mismatched = PositionView(
            product_id="B",
            classification="mismatched",
            tracker_bracket=_bracket("B", "LONG", 1),
            broker_side="SHORT",
            broker_quantity=1,
            broker_entry_price=100.0,
            mismatch_reason="side diverges",
        )
        rpt = ReconciliationReport(views=[matching, mismatched])
        assert len(rpt.views_by_classification("matching")) == 1
        assert len(rpt.views_by_classification("mismatched")) == 1
        assert len(rpt.views_by_classification("broker_only")) == 0


class TestPositionViewSummaryLine:
    def test_matching_line(self):
        v = PositionView(
            product_id="GOL-27MAY26-CDE",
            classification="matching",
            tracker_bracket=_bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
            broker_side="LONG",
            broker_quantity=2,
            broker_entry_price=4773.6,
        )
        line = v.summary_line()
        assert "MATCHING" in line
        assert "LONG 2c @ 4773.6000" in line

    def test_mismatched_line(self):
        v = PositionView(
            product_id="SLR-28APR26-CDE",
            classification="mismatched",
            tracker_bracket=_bracket("SLR-28APR26-CDE", "LONG", 2, 78.015),
            broker_side="SHORT",
            broker_quantity=1,
            broker_entry_price=77.52,
            mismatch_reason="side diverges (LONG tracked, SHORT on broker); "
            "quantity too low (1 on broker < 2 managed)",
        )
        line = v.summary_line()
        assert "MISMATCH" in line
        assert "side diverges" in line
        assert "quantity too low" in line

    def test_tracker_only_line(self):
        v = PositionView(
            product_id="SLR-28APR26-CDE",
            classification="tracker_only",
            tracker_bracket=_bracket("SLR-28APR26-CDE", "LONG", 2, 78.015),
            broker_side=None,
            broker_quantity=None,
            broker_entry_price=None,
        )
        line = v.summary_line()
        assert "TRACKER-ONLY" in line
        assert "broker flat" in line

    def test_broker_only_line(self):
        v = PositionView(
            product_id="NOL-18MAY26-CDE",
            classification="broker_only",
            tracker_bracket=None,
            broker_side="SHORT",
            broker_quantity=7,
            broker_entry_price=92.4461,
        )
        line = v.summary_line()
        assert "BROKER-ONLY" in line
        assert "SHORT 7c" in line


class TestReconcileAgainstBroker:
    async def test_empty_state_empty_broker(self):
        tracker = _make_tracker([])
        client = _make_client([])
        rpt = await reconcile(tracker, client)
        assert rpt.views == []
        assert rpt.needs_human is False

    async def test_single_matching_position(self):
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)])
        rpt = await reconcile(tracker, client)
        assert len(rpt.views) == 1
        assert rpt.views[0].classification == "matching"
        assert rpt.needs_human is False

    async def test_mismatch_side_and_quantity(self):
        # Exact shape of the 04-22 SLR incident: state LONG 2c, broker SHORT 1c.
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)])
        rpt = await reconcile(tracker, client)
        assert len(rpt.views) == 1
        v = rpt.views[0]
        assert v.classification == "mismatched"
        assert "side diverges" in v.mismatch_reason
        assert "quantity too low" in v.mismatch_reason
        assert rpt.needs_human is True

    async def test_tracker_only_broker_flat(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        client = _make_client([])
        rpt = await reconcile(tracker, client)
        assert len(rpt.views) == 1
        assert rpt.views[0].classification == "tracker_only"
        assert rpt.has_any_tracker_only is True

    async def test_broker_only_not_in_tracker(self):
        # Matches trader manually entering NOL with no YAML config; reconciler
        # reports it so menu can adopt-or-skip.
        tracker = _make_tracker([])
        client = _make_client([_broker_pos("NOL-18MAY26-CDE", "SHORT", 7, 92.45)])
        rpt = await reconcile(tracker, client)
        assert len(rpt.views) == 1
        assert rpt.views[0].classification == "broker_only"
        assert rpt.has_any_broker_only is True

    async def test_scale_in_above_managed_qty_still_matches(self):
        # S1b shape: managed_quantity=3, broker holds 5. Not a divergence.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 5, managed_quantity=3)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("GOL-27MAY26-CDE", "LONG", 5, 4773.6)])
        rpt = await reconcile(tracker, client)
        assert rpt.views[0].classification == "matching"

    async def test_reduction_below_managed_qty_is_mismatch(self):
        # Trader flattened part of the position below what GUARDIAN is
        # managing -- must HALT.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 5, managed_quantity=3)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)])
        rpt = await reconcile(tracker, client)
        assert rpt.views[0].classification == "mismatched"
        assert "quantity too low" in rpt.views[0].mismatch_reason

    async def test_mixed_full_scenario(self):
        # Three tracker brackets: one matching, one mismatched side, one
        # tracker_only. Broker also has one product the tracker doesn't.
        # Simulates a composite 04-22-ish reconciliation state.
        brackets = [
            _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
            _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015),
            _bracket("BIP-20DEC30-CDE", "SHORT", 1, 103500.0),
        ]
        broker = [
            _broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
            _broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52),
            _broker_pos("NOL-18MAY26-CDE", "SHORT", 7, 92.45),
        ]
        tracker = _make_tracker(brackets)
        client = _make_client(broker)
        rpt = await reconcile(tracker, client)
        by_pid = {v.product_id: v for v in rpt.views}
        assert by_pid["GOL-27MAY26-CDE"].classification == "matching"
        assert by_pid["SLR-28APR26-CDE"].classification == "mismatched"
        assert by_pid["BIP-20DEC30-CDE"].classification == "tracker_only"
        assert by_pid["NOL-18MAY26-CDE"].classification == "broker_only"
        assert len(rpt.views) == 4
        assert rpt.needs_human is True

    async def test_broker_missing_product_id_skipped(self):
        # Broker returns a malformed position (no product_id); must not raise.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        client = _make_client(
            [
                _broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
                {"side": "LONG", "number_of_contracts": "1"},  # no product_id
            ]
        )
        rpt = await reconcile(tracker, client)
        assert len(rpt.views) == 1
        assert rpt.views[0].classification == "matching"

    async def test_closed_brackets_excluded(self):
        # Tracker may contain closed brackets; get_active_positions filters them.
        # We just need to confirm our reconciler trusts tracker's filtering and
        # doesn't resurrect them. Simulate by making get_active_positions
        # return only the active bracket -- the closed one is implicit in
        # what the tracker's filter would have excluded.
        active = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = MagicMock()
        tracker.get_active_positions.return_value = [active]
        client = _make_client([_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)])
        rpt = await reconcile(tracker, client)
        assert len(rpt.views) == 1
        assert rpt.views[0].product_id == "GOL-27MAY26-CDE"

    async def test_client_api_error_propagates(self):
        # The reconciler does not swallow network errors -- caller must HALT
        # rather than proceed with stale state.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        client = MagicMock()
        client.list_positions = AsyncMock(side_effect=CoinbaseAPIError(502, "Bad Gateway"))
        with pytest.raises(CoinbaseAPIError):
            await reconcile(tracker, client)


class TestDetectMismatches:
    """S3 (GUARDIAN-35) tests for detect_mismatches helper.

    detect_mismatches is the per-scan divergence detector: pure-in, pure-out,
    no I/O. Caller provides broker_positions_raw (typically the result of
    client.list_positions() already fetched by PositionDetector). Only the
    'mismatched' classification is returned -- tracker_only and broker_only
    are handled by the normal offline-close and adoption paths.
    """

    def test_empty_state_empty_broker(self):
        tracker = _make_tracker([])
        assert detect_mismatches(tracker, []) == []

    def test_matching_position_returns_empty(self):
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        broker = [_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)]
        assert detect_mismatches(tracker, broker) == []

    def test_side_mismatch_detected(self):
        # 04-22 SLR shape: tracker LONG, broker SHORT.
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        broker = [_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)]
        result = detect_mismatches(tracker, broker)
        assert len(result) == 1
        bracket, reason = result[0]
        assert bracket.product_id == "SLR-28APR26-CDE"
        assert "side diverges" in reason
        assert "quantity too low" in reason

    def test_quantity_reduction_detected(self):
        # Trader manually reduced below managed_quantity.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 5, managed_quantity=3)
        tracker = _make_tracker([b])
        broker = [_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)]
        result = detect_mismatches(tracker, broker)
        assert len(result) == 1
        _, reason = result[0]
        assert "quantity too low" in reason

    def test_tracker_only_not_flagged(self):
        # Bracket exists, broker flat. NOT a divergence for per-scan purposes;
        # the offline-close path in _check_bracket_orders handles it.
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        assert detect_mismatches(tracker, []) == []

    def test_broker_only_not_flagged(self):
        # Broker has a position the tracker doesn't -- handled by adoption.
        tracker = _make_tracker([])
        broker = [_broker_pos("NOL-18MAY26-CDE", "SHORT", 7, 92.45)]
        assert detect_mismatches(tracker, broker) == []

    def test_already_diverged_bracket_skipped(self):
        # A bracket previously transitioned to diverged MUST NOT be re-flagged
        # on subsequent scans -- the hook is supposed to fire once per
        # divergence event.
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015, status="diverged")
        tracker = _make_tracker([b])
        broker = [_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)]
        assert detect_mismatches(tracker, broker) == []

    def test_scale_in_above_managed_qty_not_mismatch(self):
        # S1b long_term_hold: managed_quantity=3, broker=5. Invariant satisfied.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 5, managed_quantity=3)
        tracker = _make_tracker([b])
        broker = [_broker_pos("GOL-27MAY26-CDE", "LONG", 5, 4773.6)]
        assert detect_mismatches(tracker, broker) == []

    def test_mixed_state_returns_only_mismatches(self):
        # Three brackets: one matching, one mismatch, one tracker_only.
        # Result contains only the mismatch.
        brackets = [
            _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
            _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015),
            _bracket("BIP-20DEC30-CDE", "SHORT", 1, 103500.0),
        ]
        broker = [
            _broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
            _broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52),
            # BIP absent = tracker_only, not a divergence here
        ]
        tracker = _make_tracker(brackets)
        result = detect_mismatches(tracker, broker)
        assert len(result) == 1
        assert result[0][0].product_id == "SLR-28APR26-CDE"

    def test_broker_position_missing_product_id_skipped(self):
        # Malformed broker position (no product_id) must not raise.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        broker = [
            _broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6),
            {"side": "LONG", "number_of_contracts": "1"},  # no product_id
        ]
        assert detect_mismatches(tracker, broker) == []
