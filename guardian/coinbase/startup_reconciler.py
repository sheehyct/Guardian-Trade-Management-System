"""
Startup reconciliation: compare tracker state against broker truth before
the event loop starts.

S1a (GUARDIAN-33): refuses to start managing a bracket whose side or
managed_quantity diverges from the broker's current position. Produces a
ReconciliationReport that can be consumed either by an interactive menu
(startup_menu.py) or a non-TTY HALT path.

Invariant checked per tracked bracket:
  broker_side == bracket.side AND broker_qty >= managed_quantity

The >= on quantity (rather than exact ==) supports the S1b long_term_hold
case where the user asks GUARDIAN to manage a subset of the broker
position; broker_qty growing above managed_quantity is a valid scale-in,
not a divergence.
"""

from dataclasses import dataclass, field
from typing import Literal
import logging

from guardian.coinbase.client import CoinbaseClient
from guardian.coinbase.models import RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker

logger = logging.getLogger("guardian.coinbase.reconciler")

Classification = Literal[
    "matching",
    "mismatched",
    "tracker_only",
    "broker_only",
]


@dataclass
class PositionView:
    """One row of the reconciliation report. Captures both sides of the
    comparison plus a classification, so downstream consumers (menu,
    non-TTY HALT check, tests) can decide on action per product."""

    product_id: str
    classification: Classification
    tracker_bracket: RatchetBracket | None
    broker_side: str | None
    broker_quantity: int | None
    broker_entry_price: float | None
    mismatch_reason: str | None = None

    def summary_line(self) -> str:
        """One-line human-readable description for menu display and logs."""
        if self.classification == "matching":
            b = self.tracker_bracket
            return (
                f"{self.product_id}  MATCHING  "
                f"tracker={b.side} {b.managed_quantity}c @ {b.entry_price:.4f}, "
                f"broker={self.broker_side} {self.broker_quantity}c "
                f"@ {_fmt_opt(self.broker_entry_price)}"
            )
        if self.classification == "mismatched":
            b = self.tracker_bracket
            return (
                f"{self.product_id}  MISMATCH  "
                f"tracker={b.side} {b.managed_quantity}c @ {b.entry_price:.4f}, "
                f"broker={self.broker_side} {self.broker_quantity}c "
                f"@ {_fmt_opt(self.broker_entry_price)} -- {self.mismatch_reason}"
            )
        if self.classification == "tracker_only":
            b = self.tracker_bracket
            return (
                f"{self.product_id}  TRACKER-ONLY (broker flat)  "
                f"tracker={b.side} {b.managed_quantity}c @ {b.entry_price:.4f}"
            )
        if self.classification == "broker_only":
            return (
                f"{self.product_id}  BROKER-ONLY (no tracker state)  "
                f"broker={self.broker_side} {self.broker_quantity}c "
                f"@ {_fmt_opt(self.broker_entry_price)}"
            )
        return f"{self.product_id}  ???  classification={self.classification}"


@dataclass
class ReconciliationReport:
    """Aggregated result of reconciliation across all products touched by
    either side (tracker or broker)."""

    views: list[PositionView] = field(default_factory=list)

    @property
    def has_any_mismatch(self) -> bool:
        return any(v.classification == "mismatched" for v in self.views)

    @property
    def has_any_tracker_only(self) -> bool:
        return any(v.classification == "tracker_only" for v in self.views)

    @property
    def has_any_broker_only(self) -> bool:
        return any(v.classification == "broker_only" for v in self.views)

    @property
    def needs_human(self) -> bool:
        """True if any view requires a human decision (anything non-matching).

        The non-TTY HALT path exits non-zero when this is True.
        """
        return self.has_any_mismatch or self.has_any_tracker_only or self.has_any_broker_only

    def views_by_classification(self, cls: Classification) -> list[PositionView]:
        return [v for v in self.views if v.classification == cls]


async def reconcile(
    tracker: CoinbasePositionTracker,
    client: CoinbaseClient,
) -> ReconciliationReport:
    """Fetch broker truth, cross-reference against tracker, classify each product.

    Fetches broker positions once via client.list_positions(). Cross-
    references with tracker.get_active_positions() to classify each
    product_id seen on either side.

    Propagates CoinbaseAPIError from list_positions. The caller (main())
    should let that propagate to a HALT rather than proceed with stale
    state -- blindly starting is the exact failure mode S1a prevents.
    """
    broker_positions_raw = await client.list_positions()

    broker_by_id: dict[str, dict] = {}
    for raw in broker_positions_raw:
        pid = PositionDetector._extract_product_id(raw)
        if pid is None:
            logger.warning("Broker position missing product_id; skipping: %r", raw)
            continue
        broker_by_id[pid] = raw

    views: list[PositionView] = []
    seen_ids: set[str] = set()

    for bracket in tracker.get_active_positions():
        pid = bracket.product_id
        seen_ids.add(pid)
        raw = broker_by_id.get(pid)
        if raw is None:
            views.append(
                PositionView(
                    product_id=pid,
                    classification="tracker_only",
                    tracker_bracket=bracket,
                    broker_side=None,
                    broker_quantity=None,
                    broker_entry_price=None,
                )
            )
            continue
        b_side = PositionDetector._extract_side(raw)
        b_qty = PositionDetector._extract_quantity(raw)
        b_entry = PositionDetector._extract_entry_price(raw)
        reason = _classify_mismatch(bracket, b_side, b_qty)
        classification: Classification = "matching" if reason is None else "mismatched"
        views.append(
            PositionView(
                product_id=pid,
                classification=classification,
                tracker_bracket=bracket,
                broker_side=b_side,
                broker_quantity=b_qty,
                broker_entry_price=b_entry,
                mismatch_reason=reason,
            )
        )

    for pid, raw in broker_by_id.items():
        if pid in seen_ids:
            continue
        b_side = PositionDetector._extract_side(raw)
        b_qty = PositionDetector._extract_quantity(raw)
        b_entry = PositionDetector._extract_entry_price(raw)
        views.append(
            PositionView(
                product_id=pid,
                classification="broker_only",
                tracker_bracket=None,
                broker_side=b_side,
                broker_quantity=b_qty,
                broker_entry_price=b_entry,
            )
        )

    return ReconciliationReport(views=views)


def detect_mismatches(
    tracker: CoinbasePositionTracker,
    broker_positions_raw: list[dict],
) -> list[tuple[RatchetBracket, str]]:
    """Per-scan divergence detection: returns (bracket, reason) pairs for
    brackets whose broker counterpart violates the S1a invariant.

    S3 (GUARDIAN-35): unlike ``reconcile()`` -- which fetches broker
    positions itself and classifies every product on either side -- this
    function is pure-in, pure-out: caller provides the already-fetched
    broker positions list (typically from ``client.list_positions()`` in
    ``PositionDetector.detect_positions``). It only flags the "mismatched"
    category; tracker_only is left to the offline-close path in
    ``_check_bracket_orders`` and broker_only is left to the adoption path.

    Brackets already in ``status="diverged"`` are skipped so the caller's
    ``on_position_diverged`` hook is not re-fired on the same bracket
    every scan.
    """
    broker_by_id: dict[str, dict] = {}
    for raw in broker_positions_raw:
        pid = PositionDetector._extract_product_id(raw)
        if pid is None:
            continue
        broker_by_id[pid] = raw

    mismatches: list[tuple[RatchetBracket, str]] = []
    for bracket in tracker.get_active_positions():
        if bracket.status == "diverged":
            continue
        raw = broker_by_id.get(bracket.product_id)
        if raw is None:
            # tracker_only: bracket exists, broker flat. Not a divergence;
            # ``_check_bracket_orders`` handles the verified-close path.
            continue
        b_side = PositionDetector._extract_side(raw)
        b_qty = PositionDetector._extract_quantity(raw)
        reason = _classify_mismatch(bracket, b_side, b_qty)
        if reason is not None:
            mismatches.append((bracket, reason))
    return mismatches


def _classify_mismatch(
    bracket: RatchetBracket,
    broker_side: str | None,
    broker_quantity: int | None,
) -> str | None:
    """Check the S1a invariant for a single (bracket, broker) pair.

    Returns a human-readable reason string if the pair diverges, None if
    the pair satisfies the invariant. Multiple reasons are joined with
    "; " so the menu displays all divergences at once (side AND quantity
    can both fail, as in the 04-22 SLR incident).
    """
    managed_qty = (
        bracket.managed_quantity if bracket.managed_quantity is not None else bracket.quantity
    )
    reasons: list[str] = []
    if broker_side is None:
        reasons.append("cannot determine broker side")
    elif broker_side != bracket.side:
        reasons.append(f"side diverges ({bracket.side} tracked, {broker_side} on broker)")
    if broker_quantity is None:
        reasons.append("cannot determine broker quantity")
    elif broker_quantity < managed_qty:
        reasons.append(f"quantity too low ({broker_quantity} on broker < {managed_qty} managed)")
    return "; ".join(reasons) if reasons else None


def _fmt_opt(val: float | None) -> str:
    return f"{val:.4f}" if val is not None else "?"
