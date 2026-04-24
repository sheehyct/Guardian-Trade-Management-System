"""
Interactive startup menu for S1a reconciliation.

Presents a ReconciliationReport to the user and collects per-position
decisions. Pure function: input and output are injectable so tests can
exercise every prompt path without touching stdin/stdout.

Design principle -- safe defaults:
  - matching    -> default Enter = proceed (state and broker agree)
  - mismatched  -> default Enter = abort  (never silently proceed on divergence)
  - tracker_only-> default Enter = clear  (broker is flat; bracket is stale)
  - broker_only -> default Enter = skip   (never silently auto-adopt)

Anything the user types outside the listed options reprompts; the menu
does not advance until a recognized choice is made.
"""

from dataclasses import dataclass, field
from typing import Callable
import logging

from guardian.coinbase.startup_reconciler import PositionView, ReconciliationReport

logger = logging.getLogger("guardian.coinbase.menu")


class MenuAborted(Exception):
    """Raised when the user chooses abort at any prompt, or declines to
    confirm the final start-event-loop prompt. The caller should exit
    non-zero and leave the tracker state unchanged."""


@dataclass
class ReconciliationDecisions:
    """Per-product actions the caller applies before the event loop.

    Semantics:
      proceed    -- tracker keeps the bracket; event loop manages it
      skip       -- don't manage this session. For tracker-existing brackets,
                    remove from tracker. For broker-only, add product_id to
                    the event loop's skip_set so detect_positions does not
                    auto-adopt.
      clear      -- remove the bracket from tracker permanently (used for
                    stale tracker_only entries and mismatched entries the
                    user wants to delete rather than force-continue).
      adopt_new  -- broker-only products the user wants the event loop to
                    adopt via detect_positions. Not being in skip_set means
                    detect_positions will pick them up.

    S1b (GUARDIAN-34) enrichments:
      manage_qty_override       -- per product_id, a new managed_quantity
                                   to apply to the existing bracket before
                                   the event loop starts. Only meaningful
                                   for tracker-existing brackets (matching,
                                   mismatched); the pid is added to
                                   ``proceed`` automatically on override.
      disable_ladder_instruments -- session-level TP-ladder override. Keyed
                                   by instrument prefix (GOL, SLR, BIP).
                                   Consumed by startup_flow.apply_decisions
                                   which mutates the config to set the
                                   matching ratchet.tp_ladder to None.
    """

    proceed: set[str] = field(default_factory=set)
    skip: set[str] = field(default_factory=set)
    clear: set[str] = field(default_factory=set)
    adopt_new: set[str] = field(default_factory=set)
    manage_qty_override: dict[str, int] = field(default_factory=dict)
    disable_ladder_instruments: set[str] = field(default_factory=set)

    @classmethod
    def empty(cls) -> "ReconciliationDecisions":
        return cls()

    def touches(self, product_id: str) -> bool:
        return (
            product_id in self.proceed
            or product_id in self.skip
            or product_id in self.clear
            or product_id in self.adopt_new
            or product_id in self.manage_qty_override
        )


def run_menu(
    report: ReconciliationReport,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    known_instruments: set[str] | None = None,
) -> ReconciliationDecisions:
    """Walk the user through each PositionView and collect decisions.

    Args:
        report: the reconciliation result to present.
        input_fn / print_fn: injected I/O for testability.
        known_instruments: instrument keys (e.g. {"GOL", "SLR", "BIP"})
            known to the config. When provided, a session-level prompt
            after the per-position loop lets the operator disable TP
            ladders on a comma-separated subset. None (or empty) skips
            the prompt -- preserves S1a behavior for callers not on S1b.

    Raises:
        MenuAborted: if the user chooses [a]bort at any prompt or declines
            the final confirmation. Caller should exit non-zero.
    """
    decisions = ReconciliationDecisions()
    _print_banner(report, print_fn)

    if not report.views:
        print_fn("No positions to reconcile. Starting with clean state.")
        if known_instruments:
            _prompt_disable_ladder_session(known_instruments, decisions, input_fn, print_fn)
        _confirm_start(input_fn, print_fn)
        return decisions

    for idx, view in enumerate(report.views, start=1):
        _print_view_header(idx, len(report.views), view, print_fn)
        _prompt_for_view(view, decisions, input_fn, print_fn)
        print_fn("")

    if known_instruments:
        _prompt_disable_ladder_session(known_instruments, decisions, input_fn, print_fn)

    _print_summary(decisions, print_fn)
    _confirm_start(input_fn, print_fn)
    return decisions


def _print_banner(report: ReconciliationReport, print_fn: Callable[[str], None]) -> None:
    print_fn("=" * 66)
    print_fn("GUARDIAN startup reconciliation")
    print_fn("=" * 66)
    if not report.views:
        return
    n = len(report.views)
    matching = sum(1 for v in report.views if v.classification == "matching")
    mismatched = sum(1 for v in report.views if v.classification == "mismatched")
    tracker_only = sum(1 for v in report.views if v.classification == "tracker_only")
    broker_only = sum(1 for v in report.views if v.classification == "broker_only")
    print_fn(f"Found {n} position(s):")
    print_fn(
        f"  {matching} matching | {mismatched} mismatched | "
        f"{tracker_only} tracker-only | {broker_only} broker-only"
    )
    print_fn("")


def _print_view_header(
    idx: int, total: int, view: PositionView, print_fn: Callable[[str], None]
) -> None:
    print_fn(f"[{idx}/{total}] {view.summary_line()}")


def _prompt_for_view(
    view: PositionView,
    decisions: ReconciliationDecisions,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> None:
    pid = view.product_id
    if view.classification == "matching":

        def _manage_qty() -> None:
            _prompt_manage_qty(view, decisions, input_fn, print_fn)

        _loop_prompt(
            prompt="      [Enter=proceed] [s]kip [q] manage-qty [a]bort: ",
            handlers={
                ("", "p", "proceed"): lambda: decisions.proceed.add(pid),
                ("s", "skip"): lambda: decisions.skip.add(pid),
                ("q", "manage-qty"): _manage_qty,
                ("a", "abort"): _abort_factory(pid),
            },
            valid_hint="Enter, s, q, a",
            input_fn=input_fn,
            print_fn=print_fn,
        )
    elif view.classification == "mismatched":
        print_fn(
            "      !! state disagrees with broker !! default is abort. "
            "Proceeding would send orders against the tracker's (incorrect) view."
        )

        def _manage_qty_mismatched() -> None:
            _prompt_manage_qty(view, decisions, input_fn, print_fn)

        _loop_prompt(
            prompt="      [p]roceed anyway [s]kip [c]lear [q] manage-qty [Enter=abort]: ",
            handlers={
                ("", "a", "abort"): _abort_factory(pid),
                ("p", "proceed"): lambda: decisions.proceed.add(pid),
                ("s", "skip"): lambda: decisions.skip.add(pid),
                ("c", "clear"): lambda: decisions.clear.add(pid),
                ("q", "manage-qty"): _manage_qty_mismatched,
            },
            valid_hint="p, s, c, q, Enter",
            input_fn=input_fn,
            print_fn=print_fn,
        )
    elif view.classification == "tracker_only":
        _loop_prompt(
            prompt=("      Broker flat; tracker has a bracket. [Enter=clear] [k]eep [a]bort: "),
            handlers={
                ("", "c", "clear"): lambda: decisions.clear.add(pid),
                ("k", "keep"): lambda: decisions.proceed.add(pid),
                ("a", "abort"): _abort_factory(pid),
            },
            valid_hint="Enter, k, a",
            input_fn=input_fn,
            print_fn=print_fn,
        )
    elif view.classification == "broker_only":
        _loop_prompt(
            prompt=(
                "      Broker has a position; tracker is empty. [Enter=skip] [y] adopt [a]bort: "
            ),
            handlers={
                ("", "s", "skip"): lambda: decisions.skip.add(pid),
                ("y", "adopt"): lambda: decisions.adopt_new.add(pid),
                ("a", "abort"): _abort_factory(pid),
            },
            valid_hint="Enter, y, a",
            input_fn=input_fn,
            print_fn=print_fn,
        )
    else:
        raise ValueError(f"Unknown classification: {view.classification}")


def _loop_prompt(
    prompt: str,
    handlers: dict[tuple, Callable[[], None]],
    valid_hint: str,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> None:
    """Read input until a handler matches. Each handler either mutates
    decisions or raises MenuAborted."""
    while True:
        raw = input_fn(prompt).strip().lower()
        for keys, handler in handlers.items():
            if raw in keys:
                handler()
                return
        print_fn(f"      Unknown option {raw!r}. Valid: {valid_hint}")


def _abort_factory(pid: str) -> Callable[[], None]:
    def _abort() -> None:
        raise MenuAborted(f"User aborted at {pid}")

    return _abort


def _prompt_manage_qty(
    view: PositionView,
    decisions: ReconciliationDecisions,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> None:
    """Sub-prompt: let the operator override managed_quantity for an existing
    bracket. Bounded above by broker_quantity (you can manage fewer contracts
    than the broker holds, never more -- that would violate the S1a invariant).
    On successful override, the product is added to ``decisions.proceed`` so
    the outer prompt does not ask again. Blank input treats the sub-prompt
    as "proceed with current managed_quantity unchanged" -- dropping back
    to the main prompt would leave the view without any decision and hang
    the outer loop.
    """
    pid = view.product_id
    bracket = view.tracker_bracket
    broker_qty = view.broker_quantity
    if bracket is None or broker_qty is None or broker_qty <= 0:
        print_fn("      Cannot set manage-qty: no tracker bracket or broker qty.")
        decisions.proceed.add(pid)
        return
    current_managed = (
        bracket.managed_quantity if bracket.managed_quantity is not None else bracket.quantity
    )
    print_fn(f"      Tracker manages {current_managed} of {broker_qty} broker contract(s).")
    while True:
        raw = input_fn(
            f"      Enter new managed qty (1-{broker_qty}, Enter to keep current): "
        ).strip()
        if raw == "":
            # Treat blank as "proceed with current managed_quantity unchanged".
            decisions.proceed.add(pid)
            print_fn("      No override entered; proceeding with current managed_quantity.")
            return
        try:
            new_qty = int(raw)
        except ValueError:
            print_fn(f"      Not an integer: {raw!r}. Try again.")
            continue
        if new_qty < 1 or new_qty > broker_qty:
            print_fn(f"      Out of range: {new_qty} (must be 1..{broker_qty}). Try again.")
            continue
        decisions.manage_qty_override[pid] = new_qty
        decisions.proceed.add(pid)
        print_fn(
            f"      manage-qty override: will manage {new_qty} of {broker_qty} "
            f"for {pid} this session."
        )
        return


def _prompt_disable_ladder_session(
    known_instruments: set[str],
    decisions: ReconciliationDecisions,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> None:
    """Session-level prompt: disable the TP ladder on a comma-separated
    subset of instruments for this session. Applied by startup_flow by
    setting ``instrument.ratchet.tp_ladder = None`` so the existing
    ladder-None fallback places a single static TP at default_tp_ticks.
    The CLI flag ``--disable-ladder`` serves the same purpose for the
    non-TTY path; this is the interactive equivalent.
    """
    known_sorted = sorted(known_instruments)
    print_fn("")
    print_fn("Session TP ladder override (ratchet stays active either way):")
    print_fn(f"  known instruments: {known_sorted}")
    while True:
        raw = input_fn(
            "  Disable ladder on which instruments? (comma list, Enter to keep all): "
        ).strip()
        if raw == "":
            return
        parts = [p.strip().upper() for p in raw.split(",") if p.strip()]
        unknown = [p for p in parts if p not in known_instruments]
        if unknown:
            print_fn(
                f"      Unknown instrument key(s): {sorted(unknown)}. "
                f"Known: {known_sorted}. Try again."
            )
            continue
        decisions.disable_ladder_instruments.update(parts)
        print_fn(f"      Will disable TP ladder on: {sorted(decisions.disable_ladder_instruments)}")
        return


def _print_summary(decisions: ReconciliationDecisions, print_fn: Callable[[str], None]) -> None:
    print_fn("=" * 66)
    print_fn("Ready to start event loop with the following decisions:")
    if decisions.proceed:
        print_fn(f"  proceed:    {sorted(decisions.proceed)}")
    if decisions.skip:
        print_fn(f"  skip:       {sorted(decisions.skip)}")
    if decisions.clear:
        print_fn(f"  clear:      {sorted(decisions.clear)}")
    if decisions.adopt_new:
        print_fn(f"  adopt_new:  {sorted(decisions.adopt_new)}")
    if not any((decisions.proceed, decisions.skip, decisions.clear, decisions.adopt_new)):
        print_fn("  (no changes)")


def _confirm_start(input_fn: Callable[[str], str], print_fn: Callable[[str], None]) -> None:
    prompt = "Confirm and start event loop? [y/N]: "
    raw = input_fn(prompt).strip().lower()
    if raw not in ("y", "yes"):
        raise MenuAborted("User declined final confirmation")
