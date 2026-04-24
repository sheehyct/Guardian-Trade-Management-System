"""Tests for the S1a interactive startup menu (GUARDIAN-33).

Exercises every prompt path via injected input / print callables so that
tests never touch real stdin/stdout. A queue-backed input_fn drives the
menu through scripted scenarios; a list-backed print_fn captures output
for golden-file style assertions where shape matters.
"""

from typing import Callable

import pytest

from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.startup_menu import (
    MenuAborted,
    ReconciliationDecisions,
    run_menu,
)
from guardian.coinbase.startup_reconciler import (
    PositionView,
    ReconciliationReport,
)


def _input_queue(inputs: list[str]) -> tuple[Callable[[str], str], list[str]]:
    """Build an input_fn backed by a FIFO queue. Returns (input_fn, prompts_log)."""
    queue = list(inputs)
    prompts: list[str] = []

    def input_fn(prompt: str) -> str:
        prompts.append(prompt)
        if not queue:
            raise RuntimeError(
                f"Input queue exhausted (real usage would hang). Prompts so far: {prompts}"
            )
        return queue.pop(0)

    return input_fn, prompts


def _output_sink() -> tuple[Callable[[str], None], list[str]]:
    """Build a print_fn that appends to a list. Returns (print_fn, captured)."""
    lines: list[str] = []

    def print_fn(line: str = "") -> None:
        lines.append(line)

    return print_fn, lines


def _bracket(
    product_id: str,
    side: str = "LONG",
    quantity: int = 1,
    entry_price: float = 100.0,
    managed_quantity: int | None = None,
) -> RatchetBracket:
    return RatchetBracket(
        product_id=product_id,
        side=side,
        entry_price=entry_price,
        quantity=quantity,
        managed_quantity=managed_quantity,
    )


def _view_matching(pid: str, side: str = "LONG", qty: int = 1) -> PositionView:
    return PositionView(
        product_id=pid,
        classification="matching",
        tracker_bracket=_bracket(pid, side, qty),
        broker_side=side,
        broker_quantity=qty,
        broker_entry_price=100.0,
    )


def _view_mismatched(pid: str = "SLR-28APR26-CDE") -> PositionView:
    return PositionView(
        product_id=pid,
        classification="mismatched",
        tracker_bracket=_bracket(pid, "LONG", 2, 78.015),
        broker_side="SHORT",
        broker_quantity=1,
        broker_entry_price=77.52,
        mismatch_reason="side diverges (LONG tracked, SHORT on broker); "
        "quantity too low (1 on broker < 2 managed)",
    )


def _view_tracker_only(pid: str = "STALE-PROD") -> PositionView:
    return PositionView(
        product_id=pid,
        classification="tracker_only",
        tracker_bracket=_bracket(pid, "LONG", 2, 78.015),
        broker_side=None,
        broker_quantity=None,
        broker_entry_price=None,
    )


def _view_broker_only(pid: str = "NOL-18MAY26-CDE") -> PositionView:
    return PositionView(
        product_id=pid,
        classification="broker_only",
        tracker_bracket=None,
        broker_side="SHORT",
        broker_quantity=7,
        broker_entry_price=92.45,
    )


class TestEmptyReport:
    def test_empty_report_requires_final_confirm(self):
        input_fn, _ = _input_queue(["y"])
        print_fn, lines = _output_sink()
        rpt = ReconciliationReport()
        d = run_menu(rpt, input_fn, print_fn)
        assert d == ReconciliationDecisions.empty()
        assert any("No positions to reconcile" in line for line in lines)

    def test_empty_report_final_abort(self):
        input_fn, _ = _input_queue(["n"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport()
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)


class TestMatchingView:
    def test_enter_proceeds(self):
        input_fn, _ = _input_queue(["", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"GOL-27MAY26-CDE"}
        assert not d.skip and not d.clear and not d.adopt_new

    def test_explicit_p_proceeds(self):
        input_fn, _ = _input_queue(["p", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"GOL-27MAY26-CDE"}

    def test_s_skips(self):
        input_fn, _ = _input_queue(["s", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.skip == {"GOL-27MAY26-CDE"}
        assert not d.proceed

    def test_a_aborts(self):
        input_fn, _ = _input_queue(["a"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)


class TestMismatchedView:
    def test_enter_defaults_to_abort(self):
        # CRITICAL safety behavior: Enter on a mismatch MUST NOT default
        # to proceed. The 04-22 incident was a silently-trusted mismatch.
        input_fn, _ = _input_queue([""])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched("SLR-28APR26-CDE")])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)

    def test_explicit_a_aborts(self):
        input_fn, _ = _input_queue(["a"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched()])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)

    def test_p_proceeds_against_state(self):
        input_fn, _ = _input_queue(["p", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched("SLR-28APR26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"SLR-28APR26-CDE"}
        assert not d.skip and not d.clear

    def test_s_skips(self):
        input_fn, _ = _input_queue(["s", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched("SLR-28APR26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.skip == {"SLR-28APR26-CDE"}

    def test_c_clears(self):
        input_fn, _ = _input_queue(["c", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched("SLR-28APR26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.clear == {"SLR-28APR26-CDE"}
        assert not d.proceed

    def test_warning_is_printed(self):
        input_fn, _ = _input_queue(["a"])
        print_fn, lines = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched()])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)
        joined = "\n".join(lines)
        assert "state disagrees with broker" in joined.lower()


class TestTrackerOnlyView:
    def test_enter_defaults_to_clear(self):
        input_fn, _ = _input_queue(["", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_tracker_only("STALE-PROD")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.clear == {"STALE-PROD"}

    def test_explicit_c_clears(self):
        input_fn, _ = _input_queue(["c", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_tracker_only("STALE-PROD")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.clear == {"STALE-PROD"}

    def test_k_keeps(self):
        input_fn, _ = _input_queue(["k", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_tracker_only("STALE-PROD")])
        d = run_menu(rpt, input_fn, print_fn)
        # keep routes to proceed (bracket stays in tracker, event loop manages)
        assert d.proceed == {"STALE-PROD"}
        assert not d.clear

    def test_a_aborts(self):
        input_fn, _ = _input_queue(["a"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_tracker_only("STALE-PROD")])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)


class TestBrokerOnlyView:
    def test_enter_defaults_to_skip(self):
        # Safety: broker-only + Enter must NOT silently auto-adopt an
        # unexpected broker position.
        input_fn, _ = _input_queue(["", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_broker_only("NOL-18MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.skip == {"NOL-18MAY26-CDE"}
        assert not d.adopt_new

    def test_y_adopts(self):
        input_fn, _ = _input_queue(["y", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_broker_only("NOL-18MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.adopt_new == {"NOL-18MAY26-CDE"}
        assert not d.skip

    def test_a_aborts(self):
        input_fn, _ = _input_queue(["a"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_broker_only("NOL-18MAY26-CDE")])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)


class TestInvalidInputReprompts:
    def test_unknown_option_reprompts(self):
        # Type garbage twice, then a valid choice.
        input_fn, _ = _input_queue(["xyz", "nope", "p", "y"])
        print_fn, lines = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"GOL-27MAY26-CDE"}
        joined = "\n".join(lines)
        # Both invalid entries should have produced an "Unknown option" message
        assert joined.lower().count("unknown option") == 2

    def test_mismatched_invalid_then_valid(self):
        input_fn, _ = _input_queue(["?", "p", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_mismatched()])
        d = run_menu(rpt, input_fn, print_fn)
        assert "SLR-28APR26-CDE" in d.proceed


class TestFinalConfirmation:
    def test_y_confirms(self):
        input_fn, _ = _input_queue(["", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"GOL-27MAY26-CDE"}

    def test_yes_confirms(self):
        input_fn, _ = _input_queue(["", "yes"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"GOL-27MAY26-CDE"}

    def test_n_aborts_even_after_choices(self):
        input_fn, _ = _input_queue(["", "n"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)

    def test_empty_confirm_aborts(self):
        input_fn, _ = _input_queue(["", ""])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        with pytest.raises(MenuAborted):
            run_menu(rpt, input_fn, print_fn)


class TestMixedScenario:
    def test_full_04_22_shape(self):
        # Reconstructs the shape of the 04-22 reconciliation that S1a is
        # designed to handle: GOL matching, SLR mismatched, BIP tracker_only,
        # NOL broker_only. User clears SLR, skips NOL, keeps GOL and BIP.
        views = [
            _view_matching("GOL-27MAY26-CDE"),
            _view_mismatched("SLR-28APR26-CDE"),
            _view_tracker_only("BIP-20DEC30-CDE"),
            _view_broker_only("NOL-18MAY26-CDE"),
        ]
        rpt = ReconciliationReport(views=views)
        input_fn, _ = _input_queue(["", "c", "", "", "y"])
        #                               ^   ^   ^   ^  ^
        # matching(Enter=proceed), mismatched(c=clear),
        # tracker_only(Enter=clear), broker_only(Enter=skip), final=y
        print_fn, _ = _output_sink()
        d = run_menu(rpt, input_fn, print_fn)
        assert d.proceed == {"GOL-27MAY26-CDE"}
        assert d.clear == {"SLR-28APR26-CDE", "BIP-20DEC30-CDE"}
        assert d.skip == {"NOL-18MAY26-CDE"}
        assert d.adopt_new == set()


class TestOutputShape:
    def test_banner_includes_counts(self):
        views = [
            _view_matching("A"),
            _view_matching("B"),
            _view_mismatched("C"),
            _view_broker_only("D"),
        ]
        rpt = ReconciliationReport(views=views)
        # Make it through without aborting early -- we only care about
        # banner output here, so scripted choices matter less.
        input_fn, _ = _input_queue(["", "", "c", "", "y"])
        print_fn, lines = _output_sink()
        run_menu(rpt, input_fn, print_fn)
        joined = "\n".join(lines)
        assert "Found 4 position(s)" in joined
        assert "2 matching" in joined
        assert "1 mismatched" in joined
        assert "1 broker-only" in joined

    def test_summary_lists_decisions(self):
        rpt = ReconciliationReport(
            views=[
                _view_matching("GOL-27MAY26-CDE"),
                _view_mismatched("SLR-28APR26-CDE"),
            ]
        )
        input_fn, _ = _input_queue(["", "c", "y"])
        print_fn, lines = _output_sink()
        run_menu(rpt, input_fn, print_fn)
        joined = "\n".join(lines)
        assert "proceed" in joined
        assert "GOL-27MAY26-CDE" in joined
        assert "clear" in joined
        assert "SLR-28APR26-CDE" in joined


class TestReconciliationDecisionsHelpers:
    def test_touches_returns_true_for_tracked_ids(self):
        d = ReconciliationDecisions(proceed={"A"}, skip={"B"}, clear={"C"}, adopt_new={"D"})
        assert d.touches("A") is True
        assert d.touches("B") is True
        assert d.touches("C") is True
        assert d.touches("D") is True
        assert d.touches("E") is False

    def test_empty_factory(self):
        d = ReconciliationDecisions.empty()
        assert d.proceed == set()
        assert d.skip == set()
        assert d.clear == set()
        assert d.adopt_new == set()
        assert d.manage_qty_override == {}
        assert d.disable_ladder_instruments == set()

    def test_touches_includes_manage_qty_override(self):
        d = ReconciliationDecisions(manage_qty_override={"GOL-27MAY26-CDE": 3})
        assert d.touches("GOL-27MAY26-CDE") is True


# ---------------------------------------------------------------------------
# S1b (GUARDIAN-34) enrichments: manage-qty override + session disable-ladder
# ---------------------------------------------------------------------------


class TestMatchingManageQtyOverride:
    """`q` sub-prompt on a matching view lets the operator reduce the
    managed slice below broker_qty without editing YAML. The override is
    stored on decisions.manage_qty_override and pid is added to proceed."""

    def test_manage_qty_sets_override_and_proceeds(self):
        # broker_qty=5 in the view; operator wants to manage 2. Inputs:
        # q (open sub-prompt), 2 (new qty), y (final confirm).
        input_fn, _ = _input_queue(["q", "2", "y"])
        print_fn, _ = _output_sink()
        view = _view_matching("GOL-27MAY26-CDE", qty=5)
        rpt = ReconciliationReport(views=[view])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.manage_qty_override == {"GOL-27MAY26-CDE": 2}
        # Override implies proceed (otherwise the bracket wouldn't be managed)
        assert d.proceed == {"GOL-27MAY26-CDE"}

    def test_manage_qty_rejects_out_of_range(self):
        """Entering qty above broker_qty must reprompt rather than silently
        clip -- a managed_quantity > broker_qty would break the reconciliation
        invariant (broker_qty >= managed_quantity)."""
        # Inputs: q, 99 (rejected), 0 (rejected), 3 (accepted), y
        input_fn, prompts = _input_queue(["q", "99", "0", "3", "y"])
        print_fn, lines = _output_sink()
        view = _view_matching("GOL-27MAY26-CDE", qty=5)
        rpt = ReconciliationReport(views=[view])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.manage_qty_override == {"GOL-27MAY26-CDE": 3}
        assert any("Out of range" in line for line in lines)

    def test_manage_qty_rejects_non_integer(self):
        input_fn, _ = _input_queue(["q", "abc", "2", "y"])
        print_fn, lines = _output_sink()
        view = _view_matching("GOL-27MAY26-CDE", qty=5)
        rpt = ReconciliationReport(views=[view])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.manage_qty_override == {"GOL-27MAY26-CDE": 2}
        assert any("Not an integer" in line for line in lines)

    def test_manage_qty_empty_proceeds_with_no_override(self):
        """Enter at the sub-prompt = 'I hit q by mistake, just proceed'.
        Adds the pid to proceed with no override rather than hanging the
        outer loop waiting for a top-level action."""
        input_fn, _ = _input_queue(["q", "", "y"])
        print_fn, lines = _output_sink()
        view = _view_matching("GOL-27MAY26-CDE", qty=5)
        rpt = ReconciliationReport(views=[view])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.manage_qty_override == {}
        assert d.proceed == {"GOL-27MAY26-CDE"}
        assert any("proceeding with current" in line for line in lines)


class TestMismatchedManageQtyOverride:
    """`q` on a mismatched view is available but the operator is still
    opting to proceed-against-divergence; the sub-prompt does not bypass
    the safety model, it just lets the override happen in the same step."""

    def test_manage_qty_on_mismatched_sets_override_and_proceeds(self):
        # view has broker_qty=1 (shown as qty_too_low in mismatch_reason).
        # Manage 1 of 1.
        input_fn, _ = _input_queue(["q", "1", "y"])
        print_fn, _ = _output_sink()
        view = _view_mismatched("SLR-28APR26-CDE")  # broker_qty=1
        rpt = ReconciliationReport(views=[view])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.manage_qty_override == {"SLR-28APR26-CDE": 1}
        assert d.proceed == {"SLR-28APR26-CDE"}


class TestSessionDisableLadderPrompt:
    """Session-level prompt fires only when known_instruments is provided;
    captures a comma list into decisions.disable_ladder_instruments and
    reprompts on unknown keys."""

    def test_not_prompted_when_known_instruments_absent(self):
        # Classic S1a call site -- no known_instruments, no extra prompts.
        input_fn, prompts = _input_queue(["", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn)
        assert d.disable_ladder_instruments == set()
        # Only two prompts consumed: matching + final confirm.
        assert len(prompts) == 2

    def test_enter_keeps_all_ladders(self):
        input_fn, _ = _input_queue(["", "", "y"])
        print_fn, lines = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn, known_instruments={"GOL", "SLR", "BIP"})
        assert d.disable_ladder_instruments == set()
        # Session prompt rendered
        assert any("Session TP ladder" in line for line in lines)

    def test_comma_list_captures_keys(self):
        input_fn, _ = _input_queue(["", "GOL,BIP", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn, known_instruments={"GOL", "SLR", "BIP"})
        assert d.disable_ladder_instruments == {"GOL", "BIP"}

    def test_case_insensitive_and_whitespace_tolerant(self):
        input_fn, _ = _input_queue(["", "gol, slr ", "y"])
        print_fn, _ = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn, known_instruments={"GOL", "SLR", "BIP"})
        assert d.disable_ladder_instruments == {"GOL", "SLR"}

    def test_unknown_key_reprompts(self):
        input_fn, _ = _input_queue(["", "XYZ", "GOL", "y"])
        print_fn, lines = _output_sink()
        rpt = ReconciliationReport(views=[_view_matching("GOL-27MAY26-CDE")])
        d = run_menu(rpt, input_fn, print_fn, known_instruments={"GOL", "SLR", "BIP"})
        assert d.disable_ladder_instruments == {"GOL"}
        assert any("Unknown instrument key" in line for line in lines)

    def test_empty_report_still_gets_session_prompt(self):
        """Operator may want to disable ladders pre-emptively even with no
        currently-tracked or broker-observed positions."""
        input_fn, _ = _input_queue(["SLR", "y"])
        print_fn, lines = _output_sink()
        rpt = ReconciliationReport()
        d = run_menu(rpt, input_fn, print_fn, known_instruments={"GOL", "SLR", "BIP"})
        assert d.disable_ladder_instruments == {"SLR"}
