"""
Data models for the Coinbase FCM Futures ratchet exit manager.

RatchetBracket is the central mutable state object -- analogous to ExitBracket
in the Tradier module but tailored for linear futures P&L.
"""

from dataclasses import dataclass, field
from datetime import datetime


def compute_futures_pnl(
    side: str,
    entry_price: float,
    exit_price: float,
    tick_size: float,
    tick_value: float,
    quantity: int,
) -> float:
    """Compute realized or unrealized P&L for a futures position.

    Used by RatchetBracket.unrealized_pnl(), soft stop attribution,
    and offline close journaling.
    """
    if side == "LONG":
        pnl_ticks = (exit_price - entry_price) / tick_size
    else:
        pnl_ticks = (entry_price - exit_price) / tick_size
    return pnl_ticks * tick_value * quantity


def round_to_tick(price: float, tick_size: float) -> float:
    """Round a price to the nearest valid tick increment.

    Futures exchanges require prices at valid tick boundaries.
    Uses Decimal internally to avoid IEEE 754 floating-point midpoint errors.
    For CL (tick_size=0.01): 68.006 -> 68.01
    For GC (tick_size=0.10): 2045.06 -> 2045.10
    """
    if tick_size <= 0:
        return price
    from decimal import Decimal, ROUND_HALF_UP

    dp = _decimal_places(tick_size)
    d_price = Decimal(str(price))
    d_tick = Decimal(str(tick_size))
    ticks = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    result = float(ticks * d_tick)
    return round(result, dp)


def _decimal_places(tick_size: float) -> int:
    """Count decimal places needed for a tick size."""
    if tick_size >= 1.0:
        return 0
    s = f"{tick_size:.10f}".rstrip("0")
    if "." not in s:
        return 0
    return len(s.split(".")[1])


@dataclass
class RatchetBracket:
    """Mutable state for a single managed futures position.

    All ratchet logic reads and mutates this object.
    PositionTracker serializes it to disk for crash recovery.
    """

    # Identity
    product_id: str  # e.g. "CL-28MAR26-CDE"
    side: str  # "LONG" or "SHORT"
    entry_price: float
    quantity: int  # number of contracts (total on broker at adoption)

    # S1a (GUARDIAN-33): portion of the broker position GUARDIAN manages.
    # Defaults to `quantity` via __post_init__ when None. In S1a this always
    # equals `quantity`. In S1b the long_term_hold field on InstrumentConfig
    # will reduce it so GUARDIAN exits only the managed slice on close.
    # Reconciliation invariant: broker_side == side AND broker_qty >=
    # managed_quantity. Mismatch -> HALT at startup or status="diverged"
    # mid-session (status addition lands in S3).
    managed_quantity: int | None = None
    # Records what the broker showed at adoption so later scan cycles can
    # detect add-ons (broker_qty grows) and reductions (broker_qty shrinks
    # below managed_quantity). Populated at adoption alongside managed_quantity.
    broker_observed_quantity_at_adoption: int | None = None

    # Exit orders (tracked separately, no OCO on Coinbase)
    tp_order_id: str | None = None
    tp_price: float | None = None
    sl_order_id: str | None = None
    sl_price: float | None = None

    # Broker stop price -- where the exchange stop-limit actually sits.
    # After breakeven, ratchet steps only update sl_price (soft stop) in memory.
    # The broker stop stays frozen at breakeven to prevent race conditions.
    broker_sl_price: float | None = None

    # State machine: detected -> monitoring -> adjusting -> closed
    status: str = "detected"

    # Ratchet tracking
    ratchet_count: int = 0
    max_favorable_price: float | None = None
    max_adverse_price: float | None = None
    current_price: float | None = None
    current_bid: float | None = None
    current_ask: float | None = None
    last_price_update: datetime | None = None
    breakeven_hit: bool = False

    # Config snapshot (from InstrumentConfig at detection time)
    ratchet_step: float | None = None
    sl_trail_ratio: float | None = None
    breakeven_threshold: float | None = None
    breakeven_buffer: float | None = None
    max_ratchets: int = 20
    sl_slippage_ticks: float = 100  # limit offset between disaster stop trigger and its limit price
    disaster_stop_multiplier: float = (
        1.5  # Phase 3: broker disaster stop distance from entry, as multiple of default_sl_ticks
    )
    tick_size: float = 0.01
    tick_value: float = 1.0
    instrument_name: str | None = None

    # Phase 2 (GUARDIAN-28): scale-out TP ladder state.
    # tp_ladder_rungs: per-rung config snapshot as list of {ticks, qty_pct} dicts.
    # Stored as dicts (not Pydantic models) so to_dict/from_dict round-trip
    # through JSON without custom encoders.
    tp_ladder_rungs: list[dict] | None = None
    # tp_ladder_orders: placed rung orders as (rung_idx, order_id) pairs.
    # Preserved as tuples in memory; serialized as nested lists in JSON.
    tp_ladder_orders: list[tuple[int, str]] = field(default_factory=list)
    # tp_ladder_fills: partial-close records observed via order health polling.
    # Each entry: {rung_idx, fill_ts (iso), fill_price, qty}.
    tp_ladder_fills: list[dict] = field(default_factory=list)

    # Lifecycle
    created_at: datetime = field(default_factory=datetime.now)
    closed_at: datetime | None = None
    close_reason: str | None = (
        None  # tp_fill, tp_ladder_complete, soft_stop, disaster_stop_triggered, manual_close, closed_while_offline, flatten
    )
    realized_pnl: float | None = None

    # S2 (GUARDIAN-35): verified-close journal attribution. When a soft stop
    # submits a market order, we no longer pre-populate close_reason /
    # realized_pnl -- we park in this pending state until the next health
    # check confirms the broker position is flat via get_position() == None.
    # The 04-22 SLR incident wrote realized_pnl=-115.99 against a phantom
    # LONG while the real broker state was SHORT; this flag plus the
    # position_detector check prevents attributing a close that never happened.
    soft_stop_pending: bool = False
    soft_stop_order_id: str | None = None

    # S3 (GUARDIAN-35): per-scan divergence detection metadata. When the
    # per-scan reconciler finds that a bracket's broker counterpart violates
    # the S1a invariant (broker_side != bracket.side OR broker_qty <
    # managed_quantity), the bracket transitions to status="diverged".
    # ratchet_manager.evaluate() already filters on status in monitoring/
    # adjusting so divergence naturally halts ratchet + soft-stop dispatch.
    # position_detector skips health-check paths for diverged brackets so
    # no new orders race into a position whose true side we can't trust.
    # The operator resolves via the S1a startup menu on next restart.
    diverged_at: datetime | None = None
    diverged_reason: str | None = None

    def __post_init__(self) -> None:
        # Sync managed_quantity and broker_observed_quantity_at_adoption to
        # `quantity` when they are not explicitly provided. This keeps the
        # new fields consistent for pre-S1a code paths (adoption, tests,
        # state files without the field) while letting the S1a reconciler
        # and S1b long_term_hold logic set distinct values explicitly.
        if self.managed_quantity is None:
            self.managed_quantity = self.quantity
        if self.broker_observed_quantity_at_adoption is None:
            self.broker_observed_quantity_at_adoption = self.quantity

    def favorable_ticks(self) -> float:
        """Ticks of favorable price movement from entry."""
        if self.max_favorable_price is None:
            return 0.0
        if self.side == "LONG":
            return (self.max_favorable_price - self.entry_price) / self.tick_size
        else:
            return (self.entry_price - self.max_favorable_price) / self.tick_size

    def adverse_ticks(self) -> float:
        """Ticks of adverse price movement from entry."""
        if self.max_adverse_price is None:
            return 0.0
        if self.side == "LONG":
            return (self.entry_price - self.max_adverse_price) / self.tick_size
        else:
            return (self.max_adverse_price - self.entry_price) / self.tick_size

    def unrealized_pnl(self) -> float | None:
        """Current unrealized P&L in dollars."""
        if self.current_price is None:
            return None
        return compute_futures_pnl(
            side=self.side,
            entry_price=self.entry_price,
            exit_price=self.current_price,
            tick_size=self.tick_size,
            tick_value=self.tick_value,
            quantity=self.quantity,
        )

    def to_dict(self) -> dict:
        """Serialize to a JSON-safe dictionary."""
        return {
            "product_id": self.product_id,
            "side": self.side,
            "entry_price": self.entry_price,
            "quantity": self.quantity,
            "managed_quantity": self.managed_quantity,
            "broker_observed_quantity_at_adoption": self.broker_observed_quantity_at_adoption,
            "tp_order_id": self.tp_order_id,
            "tp_price": self.tp_price,
            "sl_order_id": self.sl_order_id,
            "sl_price": self.sl_price,
            "broker_sl_price": self.broker_sl_price,
            "status": self.status,
            "ratchet_count": self.ratchet_count,
            "max_favorable_price": self.max_favorable_price,
            "max_adverse_price": self.max_adverse_price,
            "current_price": self.current_price,
            "current_bid": self.current_bid,
            "current_ask": self.current_ask,
            "last_price_update": (
                self.last_price_update.isoformat() if self.last_price_update else None
            ),
            "breakeven_hit": self.breakeven_hit,
            "ratchet_step": self.ratchet_step,
            "sl_trail_ratio": self.sl_trail_ratio,
            "breakeven_threshold": self.breakeven_threshold,
            "breakeven_buffer": self.breakeven_buffer,
            "max_ratchets": self.max_ratchets,
            "sl_slippage_ticks": self.sl_slippage_ticks,
            "disaster_stop_multiplier": self.disaster_stop_multiplier,
            "tick_size": self.tick_size,
            "tick_value": self.tick_value,
            "instrument_name": self.instrument_name,
            "tp_ladder_rungs": self.tp_ladder_rungs,
            "tp_ladder_orders": [list(pair) for pair in self.tp_ladder_orders],
            "tp_ladder_fills": list(self.tp_ladder_fills),
            "created_at": self.created_at.isoformat(),
            "closed_at": self.closed_at.isoformat() if self.closed_at else None,
            "close_reason": self.close_reason,
            "realized_pnl": self.realized_pnl,
            "soft_stop_pending": self.soft_stop_pending,
            "soft_stop_order_id": self.soft_stop_order_id,
            "diverged_at": self.diverged_at.isoformat() if self.diverged_at else None,
            "diverged_reason": self.diverged_reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RatchetBracket":
        """Deserialize from a dictionary (state file recovery).

        Uses .get() for newer fields to maintain backward compatibility
        with state files created before those fields existed.
        """
        d = dict(data)
        # Convert ISO datetime strings back to datetime objects
        for dt_field in ("last_price_update", "created_at", "closed_at", "diverged_at"):
            val = d.get(dt_field)
            if isinstance(val, str):
                d[dt_field] = datetime.fromisoformat(val)
        # Backward compat: broker_sl_price added after initial release
        if "broker_sl_price" not in d:
            d["broker_sl_price"] = None
        # Backward compat: disaster_stop_multiplier added in Phase 3 (GUARDIAN-32).
        # Old state files default to 1.5x multiplier.
        if "disaster_stop_multiplier" not in d:
            d["disaster_stop_multiplier"] = 1.5
        # Backward compat: tp_ladder_* fields added in GUARDIAN-28. JSON stores
        # tp_ladder_orders as list-of-lists; convert back to list-of-tuples so
        # callers can rely on the in-memory type.
        d["tp_ladder_rungs"] = d.get("tp_ladder_rungs")
        raw_orders = d.get("tp_ladder_orders") or []
        d["tp_ladder_orders"] = [(int(pair[0]), str(pair[1])) for pair in raw_orders]
        d["tp_ladder_fills"] = list(d.get("tp_ladder_fills") or [])
        # Backward compat: extend_tp / tp_extension_ratio removed in GUARDIAN-30.
        # Old state files may still carry these keys; discard silently.
        d.pop("extend_tp", None)
        d.pop("tp_extension_ratio", None)
        # Backward compat: managed_quantity + broker_observed_quantity_at_adoption
        # added in S1a (GUARDIAN-33). Older state files don't carry these keys,
        # so let __post_init__ default them to `quantity` by passing None.
        d.setdefault("managed_quantity", None)
        d.setdefault("broker_observed_quantity_at_adoption", None)
        # Backward compat: soft_stop_pending + soft_stop_order_id added in S2
        # (GUARDIAN-35). Pre-S2 state files default to not-pending.
        d.setdefault("soft_stop_pending", False)
        d.setdefault("soft_stop_order_id", None)
        # Backward compat: diverged_at + diverged_reason added in S3
        # (GUARDIAN-35). Pre-S3 state files default to not-diverged.
        d.setdefault("diverged_at", None)
        d.setdefault("diverged_reason", None)
        return cls(**d)


@dataclass
class CompletedFuturesTrade:
    """Record of a completed futures trade for journaling."""

    product_id: str
    side: str
    entry_price: float
    exit_price: float | None
    quantity: int
    instrument_name: str | None
    realized_pnl: float | None
    close_reason: str
    ratchet_count: int
    hold_duration_seconds: float | None
    entry_time: datetime
    exit_time: datetime
    max_favorable_price: float | None
    max_adverse_price: float | None
    final_sl_price: float | None
    final_tp_price: float | None
    tick_size: float | None = None
    tick_value: float | None = None
    # Phase 2 (GUARDIAN-28): per-rung partial-close records. Each entry is
    # {rung_idx, fill_ts (iso), fill_price, qty}. Empty for trades without a
    # configured ladder or for trades closed via soft stop / disaster stop.
    tp_ladder_fills: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "product_id": self.product_id,
            "side": self.side,
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "quantity": self.quantity,
            "instrument_name": self.instrument_name,
            "realized_pnl": self.realized_pnl,
            "close_reason": self.close_reason,
            "ratchet_count": self.ratchet_count,
            "hold_duration_seconds": self.hold_duration_seconds,
            "entry_time": self.entry_time.isoformat(),
            "exit_time": self.exit_time.isoformat(),
            "max_favorable_price": self.max_favorable_price,
            "max_adverse_price": self.max_adverse_price,
            "final_sl_price": self.final_sl_price,
            "final_tp_price": self.final_tp_price,
            "tick_size": self.tick_size,
            "tick_value": self.tick_value,
            "tp_ladder_fills": list(self.tp_ladder_fills),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CompletedFuturesTrade":
        """Deserialize from a dictionary (journal reload).

        Uses .get() for optional/newer fields to stay backward-compatible
        with journal files written before those fields existed.
        """
        return cls(
            product_id=data["product_id"],
            side=data["side"],
            entry_price=data["entry_price"],
            exit_price=data.get("exit_price"),
            quantity=data["quantity"],
            instrument_name=data.get("instrument_name"),
            realized_pnl=data.get("realized_pnl"),
            close_reason=data["close_reason"],
            ratchet_count=data.get("ratchet_count", 0),
            hold_duration_seconds=data.get("hold_duration_seconds"),
            entry_time=datetime.fromisoformat(data["entry_time"]),
            exit_time=datetime.fromisoformat(data["exit_time"]),
            max_favorable_price=data.get("max_favorable_price"),
            max_adverse_price=data.get("max_adverse_price"),
            final_sl_price=data.get("final_sl_price"),
            final_tp_price=data.get("final_tp_price"),
            tick_size=data.get("tick_size"),
            tick_value=data.get("tick_value"),
            tp_ladder_fills=list(data.get("tp_ladder_fills") or []),
        )
