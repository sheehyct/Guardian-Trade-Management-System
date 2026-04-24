"""Tests for S1a startup flow orchestration (GUARDIAN-33).

Covers apply_decisions tracker mutations and reconcile_and_apply end-to-end
with injected I/O. The full main() wiring is integration-tested via the
event loop + detect_positions skip_set behavior in a separate test file.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.startup_flow import apply_decisions, reconcile_and_apply
from guardian.coinbase.startup_menu import MenuAborted, ReconciliationDecisions


def _bracket(
    product_id: str,
    side: str = "LONG",
    quantity: int = 1,
    entry_price: float = 100.0,
) -> RatchetBracket:
    return RatchetBracket(
        product_id=product_id,
        side=side,
        entry_price=entry_price,
        quantity=quantity,
    )


def _broker_pos(
    product_id: str,
    side: str,
    quantity: int,
    entry_price: float = 100.0,
) -> dict:
    return {
        "product_id": product_id,
        "side": side,
        "number_of_contracts": str(quantity),
        "avg_entry_price": f"{entry_price}",
    }


def _make_tracker(brackets: list[RatchetBracket]) -> MagicMock:
    """Build a tracker mock with a stateful _positions dict so
    get_position / remove_position behave realistically."""
    positions: dict[str, RatchetBracket] = {b.product_id: b for b in brackets}
    tracker = MagicMock()

    def get_position(pid: str):
        return positions.get(pid)

    def remove_position(pid: str):
        return positions.pop(pid, None)

    def get_active_positions():
        return [b for b in positions.values() if b.status != "closed"]

    tracker.get_position.side_effect = get_position
    tracker.remove_position.side_effect = remove_position
    tracker.get_active_positions.side_effect = get_active_positions
    tracker._positions = positions  # accessible for assertions
    return tracker


def _make_client(positions: list[dict]) -> MagicMock:
    client = MagicMock()
    client.list_positions = AsyncMock(return_value=list(positions))
    return client


class TestApplyDecisions:
    def test_empty_decisions_no_mutation(self):
        tracker = _make_tracker([_bracket("GOL-27MAY26-CDE", "LONG", 2)])
        skip = apply_decisions(tracker, ReconciliationDecisions.empty())
        assert skip == set()
        assert "GOL-27MAY26-CDE" in tracker._positions

    def test_clear_removes_from_tracker(self):
        tracker = _make_tracker(
            [
                _bracket("SLR-28APR26-CDE", "LONG", 2),
                _bracket("GOL-27MAY26-CDE", "LONG", 2),
            ]
        )
        decisions = ReconciliationDecisions(clear={"SLR-28APR26-CDE"})
        skip = apply_decisions(tracker, decisions)
        assert "SLR-28APR26-CDE" not in tracker._positions
        assert "GOL-27MAY26-CDE" in tracker._positions
        # clear should NOT populate skip_set -- the broker position (if any)
        # may be legitimately re-adoptable by detect_positions.
        assert skip == set()

    def test_skip_removes_from_tracker_and_populates_skip_set(self):
        tracker = _make_tracker([_bracket("NOL-18MAY26-CDE", "SHORT", 7)])
        decisions = ReconciliationDecisions(skip={"NOL-18MAY26-CDE"})
        skip = apply_decisions(tracker, decisions)
        assert "NOL-18MAY26-CDE" not in tracker._positions
        assert skip == {"NOL-18MAY26-CDE"}

    def test_skip_on_broker_only_populates_skip_set(self):
        # Broker-only scenario: tracker empty, user said skip. No tracker
        # mutation needed but skip_set must include the product so
        # detect_positions does not auto-adopt on next scan.
        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(skip={"NOL-18MAY26-CDE"})
        skip = apply_decisions(tracker, decisions)
        assert skip == {"NOL-18MAY26-CDE"}

    def test_proceed_no_mutation(self):
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2)
        tracker = _make_tracker([b])
        decisions = ReconciliationDecisions(proceed={"GOL-27MAY26-CDE"})
        skip = apply_decisions(tracker, decisions)
        assert tracker._positions.get("GOL-27MAY26-CDE") is b
        assert skip == set()

    def test_adopt_new_no_mutation(self):
        # adopt_new is broker-only + user said adopt. Tracker was already
        # empty for this product; no mutation needed, skip_set empty.
        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(adopt_new={"NOL-18MAY26-CDE"})
        skip = apply_decisions(tracker, decisions)
        assert "NOL-18MAY26-CDE" not in tracker._positions
        assert skip == set()

    def test_mixed_decisions_full_04_22_shape(self):
        # Reconstructs the shape S1a is designed to handle: GOL matching,
        # SLR mismatched (cleared), BIP tracker-only (cleared), NOL
        # broker-only (skipped).
        tracker = _make_tracker(
            [
                _bracket("GOL-27MAY26-CDE", "LONG", 2),
                _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015),
                _bracket("BIP-20DEC30-CDE", "SHORT", 1, 103500.0),
            ]
        )
        decisions = ReconciliationDecisions(
            proceed={"GOL-27MAY26-CDE"},
            clear={"SLR-28APR26-CDE", "BIP-20DEC30-CDE"},
            skip={"NOL-18MAY26-CDE"},
        )
        skip = apply_decisions(tracker, decisions)
        assert "GOL-27MAY26-CDE" in tracker._positions
        assert "SLR-28APR26-CDE" not in tracker._positions
        assert "BIP-20DEC30-CDE" not in tracker._positions
        assert skip == {"NOL-18MAY26-CDE"}

    def test_clear_nonexistent_product_is_noop(self):
        # apply_decisions should be idempotent for missing pids -- user
        # could clear a pid that was already removed by a prior run.
        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(clear={"PHANTOM-PROD"})
        skip = apply_decisions(tracker, decisions)
        assert skip == set()
        # remove_position was not called because get_position returned None
        tracker.remove_position.assert_not_called()


class TestApplyDecisionsS1bEnrichments:
    """S1b (GUARDIAN-34) additions to apply_decisions: manage_qty_override
    mutates bracket.managed_quantity/quantity on tracked brackets; the
    disable_ladder_instruments set mutates config.instruments[KEY] when
    config is provided."""

    def test_manage_qty_override_mutates_bracket(self):
        b = _bracket("GOL-27MAY26-CDE", "LONG", 5)
        tracker = _make_tracker([b])
        tracker.persist = MagicMock()
        decisions = ReconciliationDecisions(
            proceed={"GOL-27MAY26-CDE"},
            manage_qty_override={"GOL-27MAY26-CDE": 3},
        )
        apply_decisions(tracker, decisions)
        assert b.managed_quantity == 3
        assert b.quantity == 3
        tracker.persist.assert_called_once()

    def test_manage_qty_override_without_bracket_is_logged_not_raised(self, caplog):
        import logging

        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(
            manage_qty_override={"PHANTOM-PROD": 2},
        )
        with caplog.at_level(logging.WARNING, logger="guardian.coinbase.startup_flow"):
            skip = apply_decisions(tracker, decisions)
        assert skip == set()
        assert any("no tracker bracket" in r.message for r in caplog.records)

    def test_disable_ladder_instruments_mutates_config(self):
        from guardian.coinbase.config import (
            CoinbaseApiConfig,
            CoinbaseGuardianConfig,
            InstrumentConfig,
            RatchetParams,
            TPLadderRung,
        )

        ratchet = RatchetParams(
            ratchet_step=50,
            sl_trail_ratio=0.6,
            breakeven_threshold=50,
            breakeven_buffer=5,
            tp_ladder=[TPLadderRung(ticks=100, qty_pct=1.0)],
        )
        inst = InstrumentConfig(
            display_name="Gold",
            tick_size=0.1,
            tick_value=0.1,
            default_tp_ticks=300,
            default_sl_ticks=200,
            ratchet=ratchet,
        )
        config = CoinbaseGuardianConfig(api=CoinbaseApiConfig(), instruments={"GOL": inst})
        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(disable_ladder_instruments={"GOL"})
        apply_decisions(tracker, decisions, config=config)
        assert config.instruments["GOL"].ratchet.tp_ladder is None

    def test_disable_ladder_instruments_without_config_is_noop(self):
        """When S1a callers don't pass config, the disable_ladder_instruments
        set has nowhere to apply -- the function must not raise."""
        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(disable_ladder_instruments={"GOL"})
        skip = apply_decisions(tracker, decisions)  # no config
        assert skip == set()

    def test_disable_ladder_unknown_key_warns_and_continues(self, caplog):
        import logging
        from guardian.coinbase.config import (
            CoinbaseApiConfig,
            CoinbaseGuardianConfig,
        )

        config = CoinbaseGuardianConfig(api=CoinbaseApiConfig(), instruments={})
        tracker = _make_tracker([])
        decisions = ReconciliationDecisions(disable_ladder_instruments={"GOL"})
        with caplog.at_level(logging.WARNING, logger="guardian.coinbase.startup_flow"):
            apply_decisions(tracker, decisions, config=config)
        assert any("not in config.instruments" in r.message for r in caplog.records)


class TestReconcileAndApplyNonInteractive:
    async def test_clean_state_passes(self):
        # Tracker and broker both agree -> needs_human False -> returns empty.
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)])
        skip = await reconcile_and_apply(tracker, client, is_interactive=False)
        assert skip == set()
        assert "GOL-27MAY26-CDE" in tracker._positions

    async def test_empty_state_empty_broker_passes(self):
        tracker = _make_tracker([])
        client = _make_client([])
        skip = await reconcile_and_apply(tracker, client, is_interactive=False)
        assert skip == set()

    async def test_mismatch_aborts_non_interactive(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)])
        with pytest.raises(MenuAborted) as excinfo:
            await reconcile_and_apply(tracker, client, is_interactive=False)
        assert "Non-interactive" in str(excinfo.value)
        # Tracker must be unchanged on abort.
        assert "SLR-28APR26-CDE" in tracker._positions

    async def test_tracker_only_aborts_non_interactive(self):
        b = _bracket("STALE-PROD", "LONG", 2)
        tracker = _make_tracker([b])
        client = _make_client([])
        with pytest.raises(MenuAborted):
            await reconcile_and_apply(tracker, client, is_interactive=False)
        assert "STALE-PROD" in tracker._positions

    async def test_broker_only_aborts_non_interactive(self):
        # Non-interactive must not silently adopt an unexpected broker pos.
        tracker = _make_tracker([])
        client = _make_client([_broker_pos("NOL-18MAY26-CDE", "SHORT", 7, 92.45)])
        with pytest.raises(MenuAborted):
            await reconcile_and_apply(tracker, client, is_interactive=False)

    async def test_client_api_error_propagates(self):
        tracker = _make_tracker([_bracket("GOL-27MAY26-CDE", "LONG", 2)])
        client = MagicMock()
        client.list_positions = AsyncMock(side_effect=CoinbaseAPIError(502, "Bad Gateway"))
        with pytest.raises(CoinbaseAPIError):
            await reconcile_and_apply(tracker, client, is_interactive=False)


class TestReconcileAndApplyInteractive:
    def _inputs(self, inputs: list[str]):
        queue = list(inputs)

        def input_fn(prompt: str) -> str:
            if not queue:
                raise RuntimeError("Input queue exhausted")
            return queue.pop(0)

        return input_fn

    async def test_matching_with_menu_proceeds(self):
        b = _bracket("GOL-27MAY26-CDE", "LONG", 2, 4773.6)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("GOL-27MAY26-CDE", "LONG", 2, 4773.6)])
        input_fn = self._inputs(["", "y"])  # matching=Enter=proceed, final=y
        skip = await reconcile_and_apply(
            tracker,
            client,
            is_interactive=True,
            input_fn=input_fn,
            print_fn=lambda _: None,
        )
        assert skip == set()
        assert "GOL-27MAY26-CDE" in tracker._positions

    async def test_mismatch_clear_resolves_stale_slr_shape(self):
        # Exact 04-22 SLR incident shape: user chooses clear via menu.
        # End state: tracker no longer has the stale bracket; broker can
        # be re-adopted fresh on first scan (not in skip_set).
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)])
        input_fn = self._inputs(["c", "y"])  # mismatched=c=clear, final=y
        skip = await reconcile_and_apply(
            tracker,
            client,
            is_interactive=True,
            input_fn=input_fn,
            print_fn=lambda _: None,
        )
        assert "SLR-28APR26-CDE" not in tracker._positions
        assert skip == set()  # broker adoption still allowed on next scan

    async def test_mismatch_skip_populates_skip_set(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)])
        input_fn = self._inputs(["s", "y"])  # mismatched=s=skip, final=y
        skip = await reconcile_and_apply(
            tracker,
            client,
            is_interactive=True,
            input_fn=input_fn,
            print_fn=lambda _: None,
        )
        assert "SLR-28APR26-CDE" not in tracker._positions
        assert skip == {"SLR-28APR26-CDE"}

    async def test_user_aborts_propagates(self):
        b = _bracket("SLR-28APR26-CDE", "LONG", 2, 78.015)
        tracker = _make_tracker([b])
        client = _make_client([_broker_pos("SLR-28APR26-CDE", "SHORT", 1, 77.52)])
        input_fn = self._inputs([""])  # mismatched=Enter=abort
        with pytest.raises(MenuAborted):
            await reconcile_and_apply(
                tracker,
                client,
                is_interactive=True,
                input_fn=input_fn,
                print_fn=lambda _: None,
            )
        # Tracker preserved on abort.
        assert "SLR-28APR26-CDE" in tracker._positions

    async def test_broker_only_adopt_does_not_add_to_skip(self):
        tracker = _make_tracker([])
        client = _make_client([_broker_pos("NOL-18MAY26-CDE", "SHORT", 7, 92.45)])
        input_fn = self._inputs(["y", "y"])  # broker_only=y=adopt, final=y
        skip = await reconcile_and_apply(
            tracker,
            client,
            is_interactive=True,
            input_fn=input_fn,
            print_fn=lambda _: None,
        )
        assert skip == set()
        # adopt_new does not mutate tracker -- event loop picks it up.
        assert tracker._positions == {}
