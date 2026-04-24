"""Tests for the Phase 1 regime tagger (GUARDIAN-26)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from guardian.coinbase.regime_tagger import (
    ONE_MINUTE_MS,
    FIVE_MINUTES_MS,
    RegimeTagger,
    _next_ema,
)

ET = ZoneInfo("America/New_York")

PID = "GOL-27MAY26-CDE"


def _ts(year=2026, month=3, day=10, hour=12, minute=0, second=0, microsecond=0) -> int:
    """Helper: build UTC epoch-ms timestamp."""
    dt = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


# --------------------------------------------------------------------- EMA math


def test_next_ema_seeds_with_first_value():
    assert _next_ema(None, 100.0) == 100.0


def test_next_ema_progresses_toward_new_value():
    # alpha = 0.2 -- one step should move 20% toward the new value.
    assert _next_ema(100.0, 110.0) == pytest.approx(102.0, abs=1e-9)


# --------------------------------------------------------------------- first tick


def test_first_tick_returns_tod_but_no_ema_or_atr():
    tagger = RegimeTagger()
    snap = tagger.tag(PID, 4570.0, _ts(hour=14))  # 14:00 UTC -> ~10:00 ET -> 'us'
    assert snap.ema9_1m is None
    assert snap.ema9_5m is None
    assert snap.atr_5m is None
    assert snap.max_5m is None
    assert snap.ema9_1m_state is None
    assert snap.atr_pct_bucket is None
    assert snap.max_5m_pct_bucket is None
    assert snap.recent_move_bucket is None
    assert snap.tod_bucket == "us"


# --------------------------------------------------------------------- 1m rollover


def test_ema9_1m_updates_on_minute_boundary():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Minute 0: close 100
    tagger.tag(PID, 100.0, base)
    # Still minute 0: running close updates but EMA not yet rolled
    snap = tagger.tag(PID, 101.0, base + 30 * 1000)
    assert snap.ema9_1m is None

    # Minute 1: crosses boundary, previous minute's close (101) seeds the EMA.
    snap = tagger.tag(PID, 102.0, base + ONE_MINUTE_MS)
    assert snap.ema9_1m == pytest.approx(101.0)

    # Minute 2: close of minute 1 is 102, EMA becomes 0.2*102 + 0.8*101 = 101.2
    snap = tagger.tag(PID, 103.0, base + 2 * ONE_MINUTE_MS)
    assert snap.ema9_1m == pytest.approx(101.2, abs=1e-9)


def test_same_minute_ticks_update_running_close_only():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    tagger.tag(PID, 100.0, base)
    tagger.tag(PID, 101.0, base + 10_000)
    tagger.tag(PID, 99.5, base + 20_000)
    # EMA still unseeded within the same minute.
    snap = tagger.tag(PID, 99.9, base + 30_000)
    assert snap.ema9_1m is None

    # When minute 1 starts, the last close in minute 0 (99.9) seeds the EMA.
    snap = tagger.tag(PID, 100.5, base + ONE_MINUTE_MS)
    assert snap.ema9_1m == pytest.approx(99.9)


# --------------------------------------------------------------------- 5m bars


def test_atr_updates_on_5m_boundary_and_produces_state_bands():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Fill two consecutive 5-min bars with ranges of 1.0 and 2.0.
    tagger.tag(PID, 100.0, base)  # bar 0 open
    tagger.tag(PID, 101.0, base + 60_000)  # bar 0 high
    tagger.tag(PID, 100.0, base + 2 * 60_000)  # bar 0 low (range = 1.0)

    tagger.tag(PID, 100.0, base + FIVE_MINUTES_MS)  # bar 1 open
    tagger.tag(PID, 102.0, base + FIVE_MINUTES_MS + 60_000)  # bar 1 high
    tagger.tag(PID, 100.0, base + FIVE_MINUTES_MS + 2 * 60_000)  # bar 1 low (range = 2.0)

    # Crossing into bar 2 finalizes bar 1 -- ATR = mean(1.0, 2.0) = 1.5
    snap = tagger.tag(PID, 100.5, base + 2 * FIVE_MINUTES_MS)
    assert snap.atr_5m == pytest.approx(1.5)
    # ema9_5m: bar 0 close = 100.0 seeds; bar 1 close = 100.0 -> EMA stays 100.0
    assert snap.ema9_5m == pytest.approx(100.0)


def test_ema9_1m_state_classifies_above_below_near():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Seed ATR to 2.0 (two 5-min bars with range 2.0 each, then cross into bar 2).
    for i in range(2):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, 100.0, bar_base)
        tagger.tag(PID, 102.0, bar_base + 60_000)
        tagger.tag(PID, 100.0, bar_base + 2 * 60_000)
    # Bar 2 first tick: ATR now 2.0, ema9_1m seeded at minute rollovers.
    tagger.tag(PID, 100.0, base + 2 * FIVE_MINUTES_MS)

    # Force EMA value by running enough minutes.
    # After this many minute rollovers the EMA will track near 100.
    t = base + 2 * FIVE_MINUTES_MS
    for _ in range(12):
        t += ONE_MINUTE_MS
        snap = tagger.tag(PID, 100.0, t)
    assert snap.ema9_1m is not None

    band = 0.5 * snap.atr_5m  # 1.0
    ema = snap.ema9_1m

    # Price above ema + band -> "above"
    snap_above = tagger.tag(PID, ema + band + 0.01, t + 1)
    assert snap_above.ema9_1m_state == "above"

    # Price below ema - band -> "below"
    snap_below = tagger.tag(PID, ema - band - 0.01, t + 2)
    assert snap_below.ema9_1m_state == "below"

    # Price within tolerance -> "near"
    snap_near = tagger.tag(PID, ema, t + 3)
    assert snap_near.ema9_1m_state == "near"


# --------------------------------------------------------------------- atr_pct_bucket


def test_shortened_atr_lookback_surfaces_event_bars():
    """GUARDIAN-31 / Phase 1.6 regression: a single event bar amidst otherwise-
    calm flow must surface in atr_pct_bucket. Under the pre-fix 14-bar lookback
    an event bar of $60 averaged with 13 calm $15 bars yielded ~$17.5 ≈ 0.37%
    of a $4800 price -- still classified as `low`. With the 5-bar lookback the
    same event bar in a window of 4 calm + 1 event bars yields (4*$15 + $60)/5
    = $24 = 0.5% at that price, hitting the `med` threshold.
    """
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)
    price = 4800.0

    # 4 calm 5-min bars with range $15 each.
    for i in range(4):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, price, bar_base)
        tagger.tag(PID, price + 15.0, bar_base + 60_000)

    # Bar 4: event bar with range $60 (high = price+60, low = price).
    bar_base = base + 4 * FIVE_MINUTES_MS
    tagger.tag(PID, price, bar_base)
    tagger.tag(PID, price + 60.0, bar_base + 60_000)

    # Cross into bar 5 to finalize the event bar.
    snap = tagger.tag(PID, price, base + 5 * FIVE_MINUTES_MS)
    # ATR now = mean of 5 ranges = (15*4 + 60) / 5 = 24.0; 24 / 4800 = 0.5%
    assert snap.atr_5m == pytest.approx(24.0)
    # 0.5% is at the low/med boundary; strictly >= 0.5 maps to med.
    assert snap.atr_pct_bucket == "med"


def test_max_5m_pct_bucket_catches_single_event_bar():
    """The burst detector should surface a single event bar as `high` even
    when the 5-bar mean dilutes it below the threshold.
    """
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)
    price = 4800.0

    # 4 calm 5-min bars with range $15 each (0.3%).
    for i in range(4):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, price, bar_base)
        tagger.tag(PID, price + 15.0, bar_base + 60_000)

    # Bar 4: a $100 single-bar event (~2.08% of price = `high` by max bucket).
    bar_base = base + 4 * FIVE_MINUTES_MS
    tagger.tag(PID, price, bar_base)
    tagger.tag(PID, price + 100.0, bar_base + 60_000)

    # Cross into bar 5 to finalize the event bar.
    snap = tagger.tag(PID, price, base + 5 * FIVE_MINUTES_MS)

    # max_5m = 100 / 4800 * 100 = 2.08% -> "high"
    assert snap.max_5m == pytest.approx(100.0)
    assert snap.max_5m_pct_bucket == "high"

    # The mean (atr) still says "med": (4*15 + 100)/5 = 32.0; 32/4800 = 0.67%.
    assert snap.atr_pct_bucket == "med"


def test_max_5m_pct_bucket_none_before_first_bar_finalizes():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)
    snap = tagger.tag(PID, 100.0, base)
    assert snap.max_5m is None
    assert snap.max_5m_pct_bucket is None


def test_max_5m_pct_bucket_thresholds():
    """Verify low/med/high cutoffs on the burst bucket mirror atr_pct_bucket."""
    # Low: max range 0.3 at price 100 -> 0.3%, bucket "low"
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)
    tagger.tag(PID, 100.0, base)
    tagger.tag(PID, 100.3, base + 60_000)
    snap = tagger.tag(PID, 100.0, base + FIVE_MINUTES_MS)
    assert snap.max_5m == pytest.approx(0.3)
    assert snap.max_5m_pct_bucket == "low"

    # Med: max range 1.0 at price 100 -> 1.0%, bucket "med"
    tagger2 = RegimeTagger()
    tagger2.tag(PID, 100.0, base)
    tagger2.tag(PID, 101.0, base + 60_000)
    snap2 = tagger2.tag(PID, 100.0, base + FIVE_MINUTES_MS)
    assert snap2.max_5m_pct_bucket == "med"

    # High: max range 2.0 at price 100 -> 2.0%, bucket "high"
    tagger3 = RegimeTagger()
    tagger3.tag(PID, 100.0, base)
    tagger3.tag(PID, 102.0, base + 60_000)
    snap3 = tagger3.tag(PID, 100.0, base + FIVE_MINUTES_MS)
    assert snap3.max_5m_pct_bucket == "high"


def test_threshold_lookup_overrides_defaults():
    """Phase 1.6: per-product threshold override tightens the low/med band so
    the same ATR that would bucket as `low` under defaults moves to `med` for
    a low-volatility instrument.
    """
    # Custom thresholds: low < 0.15%, med < 0.40% (matching GOL/SLR live config).
    lookup = lambda pid: (0.15, 0.40) if pid == "GOL-27MAY26-CDE" else None  # noqa: E731
    tagger = RegimeTagger(threshold_lookup=lookup)
    base = _ts(hour=13, minute=0, second=0)
    price = 4800.0

    # Build 3 calm 5-min bars with range $15 each -> ATR = 15 -> 0.31% of price.
    # Under defaults (0.5%/1.5%) that's `low`; under GOL override that's `med`.
    for i in range(3):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, price, bar_base)
        tagger.tag(PID, price + 15.0, bar_base + 60_000)
    snap = tagger.tag(PID, price, base + 3 * FIVE_MINUTES_MS)
    assert snap.atr_5m == pytest.approx(15.0)
    # 15 / 4800 * 100 = 0.3125% -> "med" under (0.15, 0.40)
    assert snap.atr_pct_bucket == "med"
    # max_5m_pct_bucket uses the same thresholds
    assert snap.max_5m_pct_bucket == "med"


def test_threshold_lookup_fallback_for_unmapped_product():
    """A product_id not in the lookup dict falls back to module defaults."""
    lookup = lambda pid: (0.15, 0.40) if pid == "GOL-27MAY26-CDE" else None  # noqa: E731
    tagger = RegimeTagger(threshold_lookup=lookup)
    base = _ts(hour=13, minute=0, second=0)

    other_pid = "UNMAPPED-CDE"
    price = 100.0
    # Build 3 bars with range 0.2 -> ATR = 0.2 -> 0.2% of price.
    # Under defaults (0.5%/1.5%) that's `low`. Under custom it would be `med`.
    for i in range(3):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(other_pid, price, bar_base)
        tagger.tag(other_pid, price + 0.2, bar_base + 60_000)
    snap = tagger.tag(other_pid, price, base + 3 * FIVE_MINUTES_MS)
    assert snap.atr_pct_bucket == "low"


def test_threshold_lookup_isolates_per_product():
    """Mixing overridden and default products in one tagger must not bleed
    thresholds across products.
    """
    lookup = lambda pid: (0.15, 0.40) if pid == "TIGHT" else None  # noqa: E731
    tagger = RegimeTagger(threshold_lookup=lookup)
    base = _ts(hour=13, minute=0, second=0)

    # Both products see identical $0.30 / $100 = 0.3% ATR bars.
    for i in range(3):
        bar_base = base + i * FIVE_MINUTES_MS
        for p in ("TIGHT", "LOOSE"):
            tagger.tag(p, 100.0, bar_base)
            tagger.tag(p, 100.3, bar_base + 60_000)

    snap_tight = tagger.tag("TIGHT", 100.0, base + 3 * FIVE_MINUTES_MS)
    snap_loose = tagger.tag("LOOSE", 100.0, base + 3 * FIVE_MINUTES_MS)

    # TIGHT uses (0.15, 0.40): 0.3% -> med
    assert snap_tight.atr_pct_bucket == "med"
    # LOOSE uses defaults (0.5, 1.5): 0.3% -> low
    assert snap_loose.atr_pct_bucket == "low"


def test_threshold_lookup_called_once_per_product():
    """The lookup callback is invoked exactly once per product on first-seen;
    subsequent ticks for that product hit the cached state.
    """
    call_log: list[str] = []

    def lookup(pid: str) -> tuple[float, float] | None:
        call_log.append(pid)
        return None  # fall back to defaults

    tagger = RegimeTagger(threshold_lookup=lookup)
    ts = _ts()
    tagger.tag(PID, 100.0, ts)
    tagger.tag(PID, 100.1, ts + 1_000)
    tagger.tag(PID, 100.2, ts + 2_000)
    tagger.tag("OTHER", 50.0, ts)
    tagger.tag("OTHER", 50.1, ts + 1_000)

    # One call per distinct product_id, not per tick.
    assert call_log == [PID, "OTHER"]


def test_max_5m_memory_is_independent_of_atr_window():
    """Shortening the 5-bar ATR must not also shrink the burst-memory window.
    An event bar 10 bars ago should still show up in max_5m even though it has
    rolled out of atr_5m_ranges.
    """
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)
    price = 100.0

    # Bar 0: event bar (range 2.0)
    tagger.tag(PID, price, base)
    tagger.tag(PID, price + 2.0, base + 60_000)

    # Bars 1-10: calm bars (range 0.1), 10 of them.
    for i in range(1, 11):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, price, bar_base)
        tagger.tag(PID, price + 0.1, bar_base + 60_000)

    # Cross into bar 11; bar 10 is finalized.
    snap = tagger.tag(PID, price, base + 11 * FIVE_MINUTES_MS)

    # atr_5m (5-bar window) sees only bars 6-10, all range 0.1 -> atr = 0.1.
    assert snap.atr_5m == pytest.approx(0.1)
    assert snap.atr_pct_bucket == "low"

    # max_5m (14-bar window) still sees bar 0's event range = 2.0.
    assert snap.max_5m == pytest.approx(2.0)
    assert snap.max_5m_pct_bucket == "high"


def test_atr_pct_bucket_thresholds():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Build an ATR of ~0.3 around price 100 -> 0.3%, should bucket "low".
    for i, rng in enumerate([0.3, 0.3, 0.3]):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, 100.0, bar_base)
        tagger.tag(PID, 100.0 + rng, bar_base + 60_000)
    snap = tagger.tag(PID, 100.0, base + 3 * FIVE_MINUTES_MS)
    assert snap.atr_5m == pytest.approx(0.3, abs=1e-9)
    assert snap.atr_pct_bucket == "low"

    # Med band: ATR = 1.0 at price 100 -> 1.0%.
    tagger2 = RegimeTagger()
    for i in range(3):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger2.tag(PID, 100.0, bar_base)
        tagger2.tag(PID, 101.0, bar_base + 60_000)
    snap2 = tagger2.tag(PID, 100.0, base + 3 * FIVE_MINUTES_MS)
    assert snap2.atr_pct_bucket == "med"

    # High band: ATR = 2.0 at price 100 -> 2.0%, exceeds 1.5% threshold.
    tagger3 = RegimeTagger()
    for i in range(3):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger3.tag(PID, 100.0, bar_base)
        tagger3.tag(PID, 102.0, bar_base + 60_000)
    snap3 = tagger3.tag(PID, 100.0, base + 3 * FIVE_MINUTES_MS)
    assert snap3.atr_pct_bucket == "high"


# --------------------------------------------------------------------- tod_bucket


@pytest.mark.parametrize(
    "et_hour,expected",
    [
        (3, "europe"),
        (7, "europe"),
        (8, "us"),
        (12, "us"),
        (15, "us"),
        (16, "overnight"),
        (17, "overnight"),
        (18, "asia"),
        (22, "asia"),
        (0, "asia"),
        (1, "asia"),
    ],
)
def test_tod_bucket_session_boundaries(et_hour, expected):
    """Verify ET session boundaries across all four buckets."""
    tagger = RegimeTagger()
    # Build an ET timestamp on a weekday in standard time (March 10 2026 is Tue EDT).
    # Use a winter date (Feb) so EST is active for hours that straddle DST.
    et_dt = datetime(2026, 2, 10, et_hour, 30, tzinfo=ET)
    ts_ms = int(et_dt.astimezone(timezone.utc).timestamp() * 1000)
    snap = tagger.tag(PID, 100.0, ts_ms)
    assert snap.tod_bucket == expected


# --------------------------------------------------------------------- recent_move_bucket


def test_recent_move_bucket_quiet_normal_event():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Build a history of 5-min bars with range = 1.0 each (median -> 1.0).
    for i in range(6):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger.tag(PID, 100.0, bar_base)
        tagger.tag(PID, 101.0, bar_base + 60_000)

    # Bar 6: range will be 0.4 (< 0.5x median) -> "quiet"
    t = base + 6 * FIVE_MINUTES_MS
    tagger.tag(PID, 100.0, t)
    snap = tagger.tag(PID, 100.4, t + 60_000)
    assert snap.recent_move_bucket == "quiet"

    # Force a new bar with range ~ 1.0 -> "normal"
    tagger2 = RegimeTagger()
    for i in range(6):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger2.tag(PID, 100.0, bar_base)
        tagger2.tag(PID, 101.0, bar_base + 60_000)
    t = base + 6 * FIVE_MINUTES_MS
    tagger2.tag(PID, 100.0, t)
    snap = tagger2.tag(PID, 100.9, t + 60_000)
    assert snap.recent_move_bucket == "normal"

    # Event: range 2.5 vs median 1.0 -> ratio = 2.5 >= 2.0 -> "event"
    tagger3 = RegimeTagger()
    for i in range(6):
        bar_base = base + i * FIVE_MINUTES_MS
        tagger3.tag(PID, 100.0, bar_base)
        tagger3.tag(PID, 101.0, bar_base + 60_000)
    t = base + 6 * FIVE_MINUTES_MS
    tagger3.tag(PID, 100.0, t)
    snap = tagger3.tag(PID, 102.5, t + 60_000)
    assert snap.recent_move_bucket == "event"


def test_recent_move_bucket_none_before_two_bars():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Only one 5-min bar completed -- insufficient history.
    tagger.tag(PID, 100.0, base)
    tagger.tag(PID, 101.0, base + 60_000)
    snap = tagger.tag(PID, 100.0, base + FIVE_MINUTES_MS)
    # History length is 1 (bar 0 finalised when we crossed into bar 1); need >=2.
    assert snap.recent_move_bucket is None


# --------------------------------------------------------------------- multi-product


def test_tagger_isolates_state_per_product():
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    tagger.tag("GOL-27MAY26-CDE", 4570.0, base)
    tagger.tag("SLR-28APR26-CDE", 71.0, base)
    snap_a = tagger.tag("GOL-27MAY26-CDE", 4575.0, base + ONE_MINUTE_MS)
    snap_b = tagger.tag("SLR-28APR26-CDE", 71.1, base + ONE_MINUTE_MS)

    # Each product seeds its own EMA from its own close, not the other's.
    assert snap_a.ema9_1m == pytest.approx(4570.0)
    assert snap_b.ema9_1m == pytest.approx(71.0)


# --------------------------------------------------------------------- snapshot shape


def test_snapshot_to_dict_has_all_keys():
    tagger = RegimeTagger()
    snap = tagger.tag(PID, 100.0, _ts())
    d = snap.to_dict()
    for key in (
        "ema9_1m",
        "ema9_5m",
        "atr_5m",
        "max_5m",
        "ema9_1m_state",
        "ema9_5m_state",
        "atr_pct_bucket",
        "max_5m_pct_bucket",
        "tod_bucket",
        "recent_move_bucket",
    ):
        assert key in d


# --------------------------------------------------------------------- out-of-order


def test_late_tick_does_not_corrupt_current_bar_close():
    """A tick whose timestamp falls in a finalized bar must be rejected rather
    than silently overwrite the current bar's close. Protects Phase 7
    calibration against WebSocket reconnect replay / clock skew.

    EMA path:
      - bar 0 close = 100 seeds ema9_1m = 100 on rollover
      - bar 1 close = 200 updates ema9_1m = 0.2*200 + 0.8*100 = 120 on rollover
      - If the late tick (999) had been accepted, bar 1's close would mutate
        to 999 and the EMA after rollover would be 0.2*999 + 0.8*100 = 279.8
    """
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Establish bar 0 with close 100 and roll into bar 1 with close 200.
    tagger.tag(PID, 100.0, base)
    tagger.tag(PID, 200.0, base + ONE_MINUTE_MS)
    assert tagger.late_tick_count == 0

    # Now send a stale tick with bar 0's timestamp -- must be rejected.
    tagger.tag(PID, 999.0, base + 30_000)  # falls in bar 0
    assert tagger.late_tick_count == 1

    # Advance to bar 2; bar 1's un-corrupted close (200) feeds EMA correctly.
    snap = tagger.tag(PID, 201.0, base + 2 * ONE_MINUTE_MS)
    assert snap.ema9_1m == pytest.approx(120.0)  # not 279.8 (which corruption would produce)


def test_late_tick_does_not_corrupt_5m_high_low():
    """Late ticks must not extend the current 5-min bar's high/low with stale
    prices from an already-finalized bar."""
    tagger = RegimeTagger()
    base = _ts(hour=13, minute=0, second=0)

    # Bar 0: range 100..101
    tagger.tag(PID, 100.0, base)
    tagger.tag(PID, 101.0, base + 60_000)

    # Cross into bar 1 (finalizes bar 0).
    tagger.tag(PID, 200.0, base + FIVE_MINUTES_MS)

    # Late tick for bar 0 with an extreme price -- must be rejected.
    tagger.tag(PID, 50.0, base + 60_000)  # falls in bar 0
    assert tagger.late_tick_count >= 1

    # Cross into bar 2; bar 1's range should be [200, 200] (not polluted by 50).
    tagger.tag(PID, 205.0, base + 2 * FIVE_MINUTES_MS)
    # atr_5m_ranges contains bar 0 (1.0) and bar 1 (0.0)
    # If the late tick had been accepted, bar 1 would include 50 and range=150.
    snap = tagger.tag(PID, 205.0, base + 2 * FIVE_MINUTES_MS + 1)
    assert snap.atr_5m is not None
    assert snap.atr_5m < 10.0  # sanity: not 150/2 = 75
