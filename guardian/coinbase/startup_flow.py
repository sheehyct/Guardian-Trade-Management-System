"""
S1a startup flow: reconcile, present menu (or HALT in non-TTY), apply decisions.

Sits between CoinbasePositionTracker/CoinbaseClient construction and the
event loop start. Guarantees that the event loop never begins managing a
bracket whose side or managed_quantity diverges from broker reality.

The public entry point is `reconcile_and_apply()` which:
  1. calls `reconcile(tracker, client)` to produce a ReconciliationReport
  2. in interactive mode, feeds the report into `run_menu()`; in
     non-interactive mode, exits via MenuAborted if the report contains
     anything that requires human decision
  3. applies the collected decisions by mutating the tracker
  4. returns the skip_set to pass to CoinbaseEventLoop

Extracted from run_coinbase_guardian.py so the logic is unit-testable
without having to invoke main().
"""

from typing import Callable
import logging

from guardian.coinbase.client import CoinbaseClient
from guardian.coinbase.config import CoinbaseGuardianConfig
from guardian.coinbase.position_tracker import CoinbasePositionTracker
from guardian.coinbase.startup_menu import (
    MenuAborted,
    ReconciliationDecisions,
    run_menu,
)
from guardian.coinbase.startup_reconciler import (
    ReconciliationReport,
    reconcile,
)

logger = logging.getLogger("guardian.coinbase.startup_flow")


def apply_decisions(
    tracker: CoinbasePositionTracker,
    decisions: ReconciliationDecisions,
    config: CoinbaseGuardianConfig | None = None,
) -> set[str]:
    """Mutate tracker state (and optionally config) to reflect menu decisions.
    Returns skip_set.

    Semantics (must match docstrings in startup_menu.ReconciliationDecisions):
      - proceed   -- no tracker mutation; bracket stays, event loop manages
      - skip      -- if the product is in the tracker, remove it. Always
                     add to the returned skip_set so the event loop's
                     detect_positions does not re-adopt on the first scan.
      - clear     -- remove the bracket from the tracker. Do NOT add to
                     skip_set -- if the broker still holds the position,
                     allow detect_positions to adopt it fresh (this is the
                     "clear stale state, re-adopt from broker truth" motion).
      - adopt_new -- no tracker mutation; detect_positions will pick it up
                     on the next scan (since it's not in skip_set).

    S1b (GUARDIAN-34) enrichments applied before the event loop starts:
      - manage_qty_override -- mutate bracket.managed_quantity and
        bracket.quantity on the still-tracked bracket. The reconciliation
        invariant (broker_qty >= managed_quantity) guarantees the override
        is valid since the menu bounds input by broker_quantity.
      - disable_ladder_instruments -- mutate config.instruments[KEY].ratchet
        .tp_ladder = None. ``config`` must be provided for this to take
        effect; the S1a call path leaves config=None and skips the mutation.

    skip_set = decisions.skip, but computed here to keep the rule in one place.
    """
    for pid in decisions.clear:
        if tracker.get_position(pid) is not None:
            tracker.remove_position(pid)
            logger.info("Cleared stale bracket %s from tracker", pid)
    for pid in decisions.skip:
        if tracker.get_position(pid) is not None:
            tracker.remove_position(pid)
            logger.info("Removed %s from tracker (skipped this session)", pid)
    for pid, new_qty in decisions.manage_qty_override.items():
        bracket = tracker.get_position(pid)
        if bracket is None:
            logger.warning(
                "manage_qty_override set for %s but no tracker bracket -- skipping",
                pid,
            )
            continue
        old_managed = bracket.managed_quantity
        bracket.managed_quantity = new_qty
        bracket.quantity = new_qty
        tracker.persist()
        logger.info(
            "Applied manage_qty_override for %s: managed %s -> %d (quantity also updated)",
            pid,
            old_managed,
            new_qty,
        )
    if config is not None and decisions.disable_ladder_instruments:
        for key in decisions.disable_ladder_instruments:
            inst = config.instruments.get(key)
            if inst is None:
                logger.warning(
                    "disable_ladder_instruments includes %s but it's not in "
                    "config.instruments -- skipping",
                    key,
                )
                continue
            inst.ratchet.tp_ladder = None
            logger.info("Session override: disabled TP ladder on %s", key)
    return set(decisions.skip)


async def reconcile_and_apply(
    tracker: CoinbasePositionTracker,
    client: CoinbaseClient,
    *,
    is_interactive: bool,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    config: CoinbaseGuardianConfig | None = None,
) -> set[str]:
    """Run reconciliation end-to-end. Returns skip_set for the event loop.

    In interactive mode, presents a menu for every diverging position.
    In non-interactive mode, exits immediately (via MenuAborted) if the
    report contains anything that requires a human decision. This is the
    hard invariant S1a establishes: GUARDIAN never silently proceeds on
    divergence.

    Args:
        tracker / client: the usual.
        is_interactive: True to drive the menu, False to HALT on divergence.
        input_fn / print_fn: injected for tests.
        config: when provided, enables S1b enrichments -- the session-level
            disable-ladder prompt in the menu, and the config.instruments
            mutation in apply_decisions. S1a callers can omit it for
            backward-compatible behavior.

    Raises:
        MenuAborted: user declined at any prompt, declined the final
            confirmation, or non-interactive mode detected divergence.
            The caller should log CRITICAL and exit non-zero.
        CoinbaseAPIError: list_positions failed after the client's own
            retries. Caller should also exit non-zero rather than run
            with stale state.
    """
    report = await reconcile(tracker, client)
    _log_report_summary(report)

    if not is_interactive:
        if report.needs_human:
            raise MenuAborted(
                f"Non-interactive startup: reconciliation found "
                f"{_count_divergent(report)} position(s) requiring "
                f"operator decision (mismatched, tracker-only, or "
                f"broker-only). Start from a terminal to resolve."
            )
        return set()

    known_instruments = set(config.instruments) if config is not None else None
    decisions = run_menu(
        report,
        input_fn=input_fn,
        print_fn=print_fn,
        known_instruments=known_instruments,
    )
    return apply_decisions(tracker, decisions, config=config)


def _log_report_summary(report: ReconciliationReport) -> None:
    """Mirror the menu banner counts to the logger so non-TTY runs also
    leave forensic evidence in the log file."""
    n = len(report.views)
    if n == 0:
        logger.info("Startup reconciliation: tracker and broker both empty")
        return
    matching = len(report.views_by_classification("matching"))
    mismatched = len(report.views_by_classification("mismatched"))
    tracker_only = len(report.views_by_classification("tracker_only"))
    broker_only = len(report.views_by_classification("broker_only"))
    logger.info(
        "Startup reconciliation: %d total (%d matching, %d mismatched, "
        "%d tracker-only, %d broker-only)",
        n,
        matching,
        mismatched,
        tracker_only,
        broker_only,
    )
    for view in report.views:
        if view.classification == "matching":
            logger.info("  %s", view.summary_line())
        else:
            logger.warning("  %s", view.summary_line())


def _count_divergent(report: ReconciliationReport) -> int:
    return sum(1 for v in report.views if v.classification != "matching")
