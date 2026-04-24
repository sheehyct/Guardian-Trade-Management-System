"""
Market regime tagger for the Coinbase tick logger (Phase 1, GUARDIAN-26).

Pure/stateful tagger that annotates each tick with features used later for
velocity-threshold calibration and regime-conditional analysis. Keeps per-product
rolling state derived *from the tick stream itself* -- no dependency on
exchange candles.

Features produced:
  - ema9_1m:            9-period EMA of 1-minute closes (closes = last tick in bar)
  - ema9_5m:            9-period EMA of 5-minute closes
  - atr_5m:             rolling mean of last 5 five-minute high-low ranges
  - ema9_1m_state:      above / below / near (within 0.5 * atr_5m of ema)
  - ema9_5m_state:      above / below / near
  - atr_pct_bucket:     low (< 0.5%) / med (0.5-1.5%) / high (> 1.5%)
  - max_5m_pct_bucket:  burst detector on max of last 14 five-minute ranges;
                        same low/med/high thresholds as atr_pct_bucket but on
                        the peak instead of the mean. Orthogonal dimension for
                        per-regime calibration (Phase 7).
  - tod_bucket:         asia / europe / us / overnight (US-centric)
  - recent_move_bucket: quiet / normal / event (5-min range vs 30-min median)

Phase 1.6 recalibration (GUARDIAN-31): the primary ATR lookback was shortened
from 14 bars (70 min) to 5 bars (25 min) so single event bars are no longer
diluted by surrounding calm bars. A parallel 14-bar max-range bucket was added
to preserve burst memory over a 70-min window without re-widening the ATR.

Any feature that has not yet accumulated enough state is returned as ``None``.
Callers must treat ``None`` as "insufficient history, do not condition on this
tag" rather than implicitly bucketing.

Thread-safety: the tagger is NOT thread-safe. It is meant to be driven from the
asyncio drain loop after ticks have already been marshalled off the WS thread.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from statistics import median
from typing import Final
from zoneinfo import ZoneInfo

ThresholdLookup = Callable[[str], "tuple[float, float] | None"]

ET: Final = ZoneInfo("America/New_York")

ONE_MINUTE_MS: Final = 60_000
FIVE_MINUTES_MS: Final = 300_000

_EMA_PERIOD: Final = 9
_EMA_ALPHA: Final = 2.0 / (_EMA_PERIOD + 1)  # 0.2

_ATR_LOOKBACK_BARS: Final = 5
_MAX_RANGE_LOOKBACK_BARS: Final = 14
_RECENT_MOVE_LOOKBACK_BARS: Final = 6  # 30 minutes of 5-min bars

_ATR_PCT_LOW_MAX: Final = 0.5
_ATR_PCT_MED_MAX: Final = 1.5

_RECENT_MOVE_QUIET_RATIO: Final = 0.5
_RECENT_MOVE_EVENT_RATIO: Final = 2.0

_NEAR_BAND_ATR_FRACTION: Final = 0.5


@dataclass
class _ProductState:
    """Per-product rolling state used to derive regime features."""

    # 1-minute bar aggregation (only "close" is needed for the EMA)
    current_1m_start_ms: int | None = None
    current_1m_close: float | None = None
    ema9_1m: float | None = None

    # 5-minute bar aggregation (high and low for ATR)
    current_5m_start_ms: int | None = None
    current_5m_high: float | None = None
    current_5m_low: float | None = None
    current_5m_close: float | None = None
    ema9_5m: float | None = None

    # ATR via rolling mean of last N 5-min high-low ranges.
    atr_5m_ranges: deque[float] = field(default_factory=lambda: deque(maxlen=_ATR_LOOKBACK_BARS))
    atr_5m: float | None = None
    # Longer-window history for burst detection (max of last 14 ranges).
    # Intentionally separate deque so shortening atr_5m_ranges to 5 does not
    # collapse the burst-memory window as well.
    max_range_history: deque[float] = field(
        default_factory=lambda: deque(maxlen=_MAX_RANGE_LOOKBACK_BARS)
    )
    max_5m: float | None = None
    # 30-min range history (6 5-min bars) for recent_move_bucket.
    range_5m_history: deque[float] = field(
        default_factory=lambda: deque(maxlen=_RECENT_MOVE_LOOKBACK_BARS)
    )

    # Per-product threshold overrides (Phase 1.6). Populated once at state
    # creation from the threshold_lookup callback; no per-tick lookups.
    atr_pct_low_max: float = _ATR_PCT_LOW_MAX
    atr_pct_med_max: float = _ATR_PCT_MED_MAX


@dataclass(frozen=True)
class RegimeSnapshot:
    """Tag values emitted alongside each tick."""

    ema9_1m: float | None
    ema9_5m: float | None
    atr_5m: float | None
    max_5m: float | None
    ema9_1m_state: str | None
    ema9_5m_state: str | None
    atr_pct_bucket: str | None
    max_5m_pct_bucket: str | None
    tod_bucket: str
    recent_move_bucket: str | None

    def to_dict(self) -> dict:
        return {
            "ema9_1m": self.ema9_1m,
            "ema9_5m": self.ema9_5m,
            "atr_5m": self.atr_5m,
            "max_5m": self.max_5m,
            "ema9_1m_state": self.ema9_1m_state,
            "ema9_5m_state": self.ema9_5m_state,
            "atr_pct_bucket": self.atr_pct_bucket,
            "max_5m_pct_bucket": self.max_5m_pct_bucket,
            "tod_bucket": self.tod_bucket,
            "recent_move_bucket": self.recent_move_bucket,
        }


class RegimeTagger:
    """Emits a :class:`RegimeSnapshot` for each tick.

    Maintains per-product rolling state; the same tagger instance can be fed
    multiple products as long as ticks for each product arrive in timestamp
    order. Out-of-order ticks within the same bar are tolerated via high/low
    accumulation but EMA updates cross a bar boundary only when the tick
    timestamp enters a strictly-newer bar.
    """

    def __init__(self, threshold_lookup: ThresholdLookup | None = None) -> None:
        """Construct the tagger.

        ``threshold_lookup`` is an optional callable that returns
        ``(low_max_pct, med_max_pct)`` for a given product_id, or ``None`` to
        fall back to the module defaults. The callback is invoked exactly once
        per product the first time that product is seen; results are cached on
        the per-product state.
        """
        self._states: dict[str, _ProductState] = {}
        self._threshold_lookup = threshold_lookup
        self._late_tick_count: int = 0

    def _get_state(self, product_id: str) -> _ProductState:
        state = self._states.get(product_id)
        if state is not None:
            return state
        low_max: float = _ATR_PCT_LOW_MAX
        med_max: float = _ATR_PCT_MED_MAX
        if self._threshold_lookup is not None:
            override = self._threshold_lookup(product_id)
            if override is not None:
                low_max, med_max = override
        state = _ProductState(atr_pct_low_max=low_max, atr_pct_med_max=med_max)
        self._states[product_id] = state
        return state

    def tag(self, product_id: str, price: float, ts_ms: int) -> RegimeSnapshot:
        state = self._get_state(product_id)

        accepted_1m = self._update_1m(state, price, ts_ms)
        accepted_5m = self._update_5m(state, price, ts_ms)
        if not (accepted_1m and accepted_5m):
            self._late_tick_count += 1

        ema9_1m_state = _ema_state(price, state.ema9_1m, state.atr_5m)
        ema9_5m_state = _ema_state(price, state.ema9_5m, state.atr_5m)
        atr_pct_bucket = _atr_pct_bucket(
            price, state.atr_5m, state.atr_pct_low_max, state.atr_pct_med_max
        )
        max_5m_pct_bucket = _max_5m_pct_bucket(
            price, state.max_5m, state.atr_pct_low_max, state.atr_pct_med_max
        )
        recent_move_bucket = _recent_move_bucket(state)

        return RegimeSnapshot(
            ema9_1m=state.ema9_1m,
            ema9_5m=state.ema9_5m,
            atr_5m=state.atr_5m,
            max_5m=state.max_5m,
            ema9_1m_state=ema9_1m_state,
            ema9_5m_state=ema9_5m_state,
            atr_pct_bucket=atr_pct_bucket,
            max_5m_pct_bucket=max_5m_pct_bucket,
            tod_bucket=_tod_bucket(ts_ms),
            recent_move_bucket=recent_move_bucket,
        )

    @property
    def late_tick_count(self) -> int:
        """Number of ticks rejected because their timestamp fell in an
        already-finalized bar (WebSocket reconnect replay, clock skew, etc.)."""
        return self._late_tick_count

    @staticmethod
    def _update_1m(state: _ProductState, price: float, ts_ms: int) -> bool:
        """Return True if the tick was accepted, False if it was a late tick
        whose bar has already been finalized."""
        bar_start = ts_ms - (ts_ms % ONE_MINUTE_MS)
        if state.current_1m_start_ms is None:
            state.current_1m_start_ms = bar_start
            state.current_1m_close = price
            return True

        if bar_start > state.current_1m_start_ms:
            # Close the previous 1-min bar using its last observed close and
            # update the EMA. Any bars skipped entirely (quiet market) stay
            # "flat" -- the EMA is not back-filled, which matches typical
            # behavior when EMAs are fed only realised closes.
            prev_close = state.current_1m_close
            if prev_close is not None:
                state.ema9_1m = _next_ema(state.ema9_1m, prev_close)
            state.current_1m_start_ms = bar_start
            state.current_1m_close = price
            return True

        if bar_start == state.current_1m_start_ms:
            # Same bar -- update running close.
            state.current_1m_close = price
            return True

        # bar_start < current_1m_start_ms: a tick from an already-finalized bar.
        # Reject rather than corrupt the current bar's close.
        return False

    @staticmethod
    def _update_5m(state: _ProductState, price: float, ts_ms: int) -> bool:
        """Return True if the tick was accepted, False if it was late."""
        bar_start = ts_ms - (ts_ms % FIVE_MINUTES_MS)
        if state.current_5m_start_ms is None:
            state.current_5m_start_ms = bar_start
            state.current_5m_high = price
            state.current_5m_low = price
            state.current_5m_close = price
            return True

        if bar_start > state.current_5m_start_ms:
            # Finalize previous bar: push its range, update EMA, then roll.
            if state.current_5m_high is not None and state.current_5m_low is not None:
                rng = state.current_5m_high - state.current_5m_low
                state.atr_5m_ranges.append(rng)
                state.max_range_history.append(rng)
                state.range_5m_history.append(rng)
                state.atr_5m = (
                    sum(state.atr_5m_ranges) / len(state.atr_5m_ranges)
                    if state.atr_5m_ranges
                    else None
                )
                state.max_5m = max(state.max_range_history) if state.max_range_history else None
            if state.current_5m_close is not None:
                state.ema9_5m = _next_ema(state.ema9_5m, state.current_5m_close)
            state.current_5m_start_ms = bar_start
            state.current_5m_high = price
            state.current_5m_low = price
            state.current_5m_close = price
            return True

        if bar_start == state.current_5m_start_ms:
            # Same 5-min bar -- extend high/low, update running close.
            if state.current_5m_high is None or price > state.current_5m_high:
                state.current_5m_high = price
            if state.current_5m_low is None or price < state.current_5m_low:
                state.current_5m_low = price
            state.current_5m_close = price
            return True

        # bar_start < current_5m_start_ms: late tick from a finalized 5-min bar.
        return False


def _next_ema(prev: float | None, value: float) -> float:
    """Standard EMA update. Seeds with the first value when prev is None."""
    if prev is None:
        return value
    return _EMA_ALPHA * value + (1.0 - _EMA_ALPHA) * prev


def _ema_state(price: float, ema: float | None, atr: float | None) -> str | None:
    """Classify price relative to an EMA using a 0.5 * ATR tolerance band."""
    if ema is None or atr is None or atr <= 0:
        return None
    band = _NEAR_BAND_ATR_FRACTION * atr
    if price > ema + band:
        return "above"
    if price < ema - band:
        return "below"
    return "near"


def _atr_pct_bucket(
    price: float,
    atr: float | None,
    low_max: float = _ATR_PCT_LOW_MAX,
    med_max: float = _ATR_PCT_MED_MAX,
) -> str | None:
    if atr is None or price <= 0:
        return None
    atr_pct = (atr / price) * 100.0
    if atr_pct < low_max:
        return "low"
    if atr_pct < med_max:
        return "med"
    return "high"


def _max_5m_pct_bucket(
    price: float,
    max_range: float | None,
    low_max: float = _ATR_PCT_LOW_MAX,
    med_max: float = _ATR_PCT_MED_MAX,
) -> str | None:
    """Classify the largest recent 5-min range as low/med/high of current price.

    Parallel to :func:`_atr_pct_bucket` but operates on the peak of the 14-bar
    window instead of the 5-bar mean. Catches single event bars that a mean
    dilutes -- a 2% single-bar move surfaces as `high` here even when the mean
    over 5 bars rounds down to `med` or `low`.
    """
    if max_range is None or price <= 0:
        return None
    pct = (max_range / price) * 100.0
    if pct < low_max:
        return "low"
    if pct < med_max:
        return "med"
    return "high"


def _recent_move_bucket(state: _ProductState) -> str | None:
    if len(state.range_5m_history) < 2:
        return None
    if state.current_5m_high is None or state.current_5m_low is None:
        return None
    current_range = state.current_5m_high - state.current_5m_low
    past_ranges = list(state.range_5m_history)
    med = median(past_ranges)
    if med <= 0:
        return "quiet" if current_range == 0 else "event"
    ratio = current_range / med
    if ratio < _RECENT_MOVE_QUIET_RATIO:
        return "quiet"
    if ratio >= _RECENT_MOVE_EVENT_RATIO:
        return "event"
    return "normal"


def _tod_bucket(ts_ms: int) -> str:
    """US-centric time-of-day bucket.

    Uses ET (America/New_York) so DST transitions are handled automatically.
    Bucket boundaries are session-oriented for US index / metal futures:
      - asia:      18:00 ET -> 02:00 ET  (evening overnight into early morning)
      - europe:    02:00 ET -> 08:00 ET
      - us:        08:00 ET -> 16:00 ET  (US RTH)
      - overnight: 16:00 ET -> 18:00 ET  (post-close gap before Asia re-opens)
    """
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(ET)
    hour = dt.hour
    if 2 <= hour < 8:
        return "europe"
    if 8 <= hour < 16:
        return "us"
    if 16 <= hour < 18:
        return "overnight"
    return "asia"
