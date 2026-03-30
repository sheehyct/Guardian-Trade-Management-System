"""
Data models for the Coinbase FCM Futures ratchet exit manager.

RatchetBracket is the central mutable state object -- analogous to ExitBracket
in the Tradier module but tailored for linear futures P&L.
"""

from dataclasses import dataclass, field
from datetime import datetime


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
    quantity: int  # number of contracts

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
    extend_tp: bool = False
    tp_extension_ratio: float = 0.0
    max_ratchets: int = 20
    sl_slippage_ticks: float = 100  # limit offset for broker safety net stop
    tick_size: float = 0.01
    tick_value: float = 1.0
    instrument_name: str | None = None

    # Lifecycle
    created_at: datetime = field(default_factory=datetime.now)
    closed_at: datetime | None = None
    close_reason: str | None = None  # tp_fill, sl_fill, manual_close, closed_while_offline, flatten
    realized_pnl: float | None = None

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
        if self.side == "LONG":
            ticks = (self.current_price - self.entry_price) / self.tick_size
        else:
            ticks = (self.entry_price - self.current_price) / self.tick_size
        return ticks * self.tick_value * self.quantity

    def to_dict(self) -> dict:
        """Serialize to a JSON-safe dictionary."""
        return {
            "product_id": self.product_id,
            "side": self.side,
            "entry_price": self.entry_price,
            "quantity": self.quantity,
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
            "extend_tp": self.extend_tp,
            "tp_extension_ratio": self.tp_extension_ratio,
            "max_ratchets": self.max_ratchets,
            "sl_slippage_ticks": self.sl_slippage_ticks,
            "tick_size": self.tick_size,
            "tick_value": self.tick_value,
            "instrument_name": self.instrument_name,
            "created_at": self.created_at.isoformat(),
            "closed_at": self.closed_at.isoformat() if self.closed_at else None,
            "close_reason": self.close_reason,
            "realized_pnl": self.realized_pnl,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RatchetBracket":
        """Deserialize from a dictionary (state file recovery).

        Uses .get() for newer fields to maintain backward compatibility
        with state files created before those fields existed.
        """
        d = dict(data)
        # Convert ISO datetime strings back to datetime objects
        for dt_field in ("last_price_update", "created_at", "closed_at"):
            val = d.get(dt_field)
            if isinstance(val, str):
                d[dt_field] = datetime.fromisoformat(val)
        # Backward compat: broker_sl_price added after initial release
        if "broker_sl_price" not in d:
            d["broker_sl_price"] = None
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
        }
