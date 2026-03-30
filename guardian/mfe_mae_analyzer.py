"""
MFE/MAE statistical analysis engine.

Analyzes completed trades to suggest exit parameters per category.
Produces directional guidance -- not optimization -- from historical data.

Core insight (John Sweeney, TASC): MAE differentiates normal drawdown
from abnormal drawdown at which trades typically do not recover.
GUARDIAN extends this from static analysis to dynamic feedback.
"""

import logging
import statistics
from dataclasses import dataclass, field
from datetime import datetime

from guardian.tradesviz_importer import ImportedTrade

logger = logging.getLogger("guardian.analyzer")

# Minimum trades needed for suggestions at each confidence level
MIN_SAMPLE_MODERATE = 20
MIN_SAMPLE_HIGH = 50


@dataclass
class CategoryStats:
    """Descriptive statistics for a trade category."""

    category_key: str
    total_trades: int
    trades_with_mfe: int
    win_rate: float

    # P&L
    avg_pnl_dollars: float
    avg_pnl_pct: float
    total_pnl_dollars: float

    # MFE distribution
    mfe_median: float
    mfe_p25: float
    mfe_p75: float

    # MAE distribution
    mae_median: float

    # Winner MAE (how far winners go against before recovering)
    winner_mae_p90: float | None  # 90% of winners stayed above this

    # ETD (End Trade Drawdown -- profit given back from peak)
    etd_median: float
    pct_high_etd: float  # fraction of trades giving back >10%

    # Hold duration
    avg_hold_seconds: float


@dataclass
class ExitSuggestion:
    """A suggested set of exit parameters for a trade category."""

    category_key: str
    sample_size: int
    confidence: str  # "low", "moderate", "high"

    # Current defaults for comparison
    current_profit_target: float
    current_stop_loss: float

    # Suggested parameters
    suggested_profit_target: float
    suggested_stop_loss: float
    suggest_trailing_stop: bool
    trailing_activation_pct: float | None = None
    trailing_distance_pct: float | None = None

    # Supporting data
    stats: CategoryStats | None = None
    reasoning: str = ""

    def summary(self) -> str:
        lines = [
            f"Category: {self.category_key} ({self.sample_size} trades, {self.confidence} confidence)",
            f"  Current:   target=+{self.current_profit_target:.0%}  stop=-{self.current_stop_loss:.0%}",
            f"  Suggested: target=+{self.suggested_profit_target:.0%}  stop=-{self.suggested_stop_loss:.0%}",
        ]
        if self.suggest_trailing_stop:
            lines.append(
                f"  Trailing:  activate at +{self.trailing_activation_pct:.0%}, "
                f"trail {self.trailing_distance_pct:.0%} behind peak"
            )
        if self.reasoning:
            lines.append(f"  Reasoning: {self.reasoning}")
        return "\n".join(lines)


@dataclass
class AnalysisReport:
    """Full analysis report across all categories."""

    generated_at: datetime = field(default_factory=datetime.now)
    total_trades: int = 0
    total_with_mfe: int = 0
    suggestions: list[ExitSuggestion] = field(default_factory=list)
    insufficient_data: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            "=" * 70,
            "GUARDIAN MFE/MAE ANALYSIS REPORT",
            f"Generated: {self.generated_at:%Y-%m-%d %H:%M}",
            f"Total trades analyzed: {self.total_trades} ({self.total_with_mfe} with MFE/MAE)",
            "=" * 70,
            "",
        ]
        for s in self.suggestions:
            lines.append(s.summary())
            lines.append("")
        if self.insufficient_data:
            lines.append(f"Insufficient data ({len(self.insufficient_data)} categories):")
            for cat in self.insufficient_data:
                lines.append(f"  - {cat}")
        return "\n".join(lines)


def _percentile(values: list[float], pct: float) -> float:
    """Compute percentile from a sorted-capable list."""
    if not values:
        return 0.0
    s = sorted(values)
    idx = int(len(s) * pct)
    idx = min(idx, len(s) - 1)
    return s[idx]


def compute_category_stats(
    category_key: str,
    trades: list[ImportedTrade],
) -> CategoryStats | None:
    """Compute descriptive statistics for a category of trades.

    Returns None if no trades have MFE/MAE data.
    """
    with_mfe = [t for t in trades if t.mfe_pct is not None and t.mae_pct is not None]
    if not with_mfe:
        return None

    winners = [t for t in with_mfe if t.pnl_dollars > 0]
    win_rate = len(winners) / len(with_mfe)

    pnl_dollars = [t.pnl_dollars for t in with_mfe]
    pnl_pcts = [t.pnl_percent for t in with_mfe]
    mfe_pcts = [t.mfe_pct for t in with_mfe]
    mae_pcts = [t.mae_pct for t in with_mfe]
    etd_pcts = [t.etd_pct for t in with_mfe if t.etd_pct is not None]
    hold_secs = [t.hold_duration_seconds for t in with_mfe]

    # Winner MAE: how far winners dipped before recovering
    winner_mae_abs = [abs(t.mae_pct) for t in winners if t.mae_pct is not None]
    winner_mae_p90 = _percentile(winner_mae_abs, 0.90) if winner_mae_abs else None

    # ETD analysis
    high_etd = sum(1 for e in etd_pcts if e > 0.10) if etd_pcts else 0
    pct_high_etd = high_etd / len(etd_pcts) if etd_pcts else 0.0

    return CategoryStats(
        category_key=category_key,
        total_trades=len(trades),
        trades_with_mfe=len(with_mfe),
        win_rate=win_rate,
        avg_pnl_dollars=statistics.mean(pnl_dollars),
        avg_pnl_pct=statistics.mean(pnl_pcts),
        total_pnl_dollars=sum(pnl_dollars),
        mfe_median=statistics.median(mfe_pcts),
        mfe_p25=_percentile(mfe_pcts, 0.25),
        mfe_p75=_percentile(mfe_pcts, 0.75),
        mae_median=statistics.median(mae_pcts),
        winner_mae_p90=winner_mae_p90,
        etd_median=statistics.median(etd_pcts) if etd_pcts else 0.0,
        pct_high_etd=pct_high_etd,
        avg_hold_seconds=statistics.mean(hold_secs) if hold_secs else 0.0,
    )


def suggest_exit_params(
    stats: CategoryStats,
    current_target: float = 0.20,
    current_stop: float = 0.10,
) -> ExitSuggestion:
    """Generate exit parameter suggestions from category statistics.

    Philosophy: conservative, directional guidance. We clamp extreme
    values and default to keeping current parameters when the data
    is ambiguous.
    """
    n = stats.trades_with_mfe

    if n >= MIN_SAMPLE_HIGH:
        confidence = "high"
    elif n >= MIN_SAMPLE_MODERATE:
        confidence = "moderate"
    else:
        confidence = "low"

    # --- Profit target suggestion ---
    # Blend of median MFE (conservative) and P75 MFE (optimistic).
    # Clamp to reasonable range: don't go below 10% or above 100%.
    raw_target = stats.mfe_median * 0.7 + stats.mfe_p75 * 0.3
    suggested_target = max(0.10, min(1.00, raw_target))

    # If the suggested target is within 5pp of current, keep current
    if abs(suggested_target - current_target) < 0.05:
        suggested_target = current_target

    # --- Stop loss suggestion ---
    # Based on winner MAE P90 + buffer. The logic: if 90% of winners
    # never went below -X%, then a stop at -X% would preserve most
    # winners while cutting deeper losers.
    # Clamp: no tighter than 8%, no wider than 50%.
    if stats.winner_mae_p90 is not None:
        raw_stop = stats.winner_mae_p90 * 1.10  # 10% buffer
        suggested_stop = max(0.08, min(0.50, raw_stop))
    else:
        suggested_stop = current_stop

    # If suggested stop is within 3pp of current, keep current
    if abs(suggested_stop - current_stop) < 0.03:
        suggested_stop = current_stop

    # --- Trailing stop suggestion ---
    # If >30% of trades give back >10% from peak, trailing stops
    # would materially help capture more profit.
    suggest_trailing = stats.pct_high_etd > 0.30
    trailing_activation = None
    trailing_distance = None

    if suggest_trailing:
        # Activate trailing stop after reaching P25 MFE (early profit zone)
        trailing_activation = max(0.05, stats.mfe_p25)
        # Trail distance: median ETD * 1.2 (a little slack)
        trailing_distance = max(0.05, stats.etd_median * 1.2)

    # --- Build reasoning ---
    reasons = []

    if suggested_target != current_target:
        direction = "up" if suggested_target > current_target else "down"
        reasons.append(
            f"Median MFE is {stats.mfe_median:+.0%} (P75={stats.mfe_p75:+.0%}), "
            f"suggesting target adjustment {direction} from {current_target:.0%} "
            f"to {suggested_target:.0%}"
        )

    if suggested_stop != current_stop:
        reasons.append(
            f"Winner MAE P90 is {stats.winner_mae_p90:.0%} -- "
            f"90% of winners never dipped below this"
        )

    if suggest_trailing:
        reasons.append(
            f"{stats.pct_high_etd:.0%} of trades gave back >10% from peak "
            f"(median ETD={stats.etd_median:+.0%})"
        )

    if not reasons:
        reasons.append("Current parameters are reasonable for this category")

    return ExitSuggestion(
        category_key=stats.category_key,
        sample_size=n,
        confidence=confidence,
        current_profit_target=current_target,
        current_stop_loss=current_stop,
        suggested_profit_target=suggested_target,
        suggested_stop_loss=suggested_stop,
        suggest_trailing_stop=suggest_trailing,
        trailing_activation_pct=trailing_activation,
        trailing_distance_pct=trailing_distance,
        stats=stats,
        reasoning="; ".join(reasons),
    )


def analyze_trades(
    trades: list[ImportedTrade],
    current_target: float = 0.20,
    current_stop: float = 0.10,
    min_sample: int = MIN_SAMPLE_MODERATE,
) -> AnalysisReport:
    """Run full MFE/MAE analysis across all trade categories.

    Args:
        trades: List of imported trades (from TradesVizImporter).
        current_target: Current default profit target percentage.
        current_stop: Current default stop loss percentage.
        min_sample: Minimum trades with MFE/MAE data to produce a suggestion.

    Returns:
        AnalysisReport with per-category suggestions.
    """
    from collections import defaultdict

    report = AnalysisReport(
        total_trades=len(trades),
        total_with_mfe=sum(1 for t in trades if t.mfe_pct is not None),
    )

    # Group by category
    by_cat: dict[str, list[ImportedTrade]] = defaultdict(list)
    for t in trades:
        by_cat[str(t.category)].append(t)

    # Analyze each category
    for cat_key in sorted(by_cat.keys(), key=lambda k: -len(by_cat[k])):
        cat_trades = by_cat[cat_key]
        stats = compute_category_stats(cat_key, cat_trades)

        if stats is None or stats.trades_with_mfe < min_sample:
            report.insufficient_data.append(
                f"{cat_key} ({len(cat_trades)} total, "
                f"{stats.trades_with_mfe if stats else 0} with MFE/MAE)"
            )
            continue

        suggestion = suggest_exit_params(stats, current_target, current_stop)
        report.suggestions.append(suggestion)

    logger.info(
        "Analysis complete: %d categories with suggestions, %d insufficient data",
        len(report.suggestions),
        len(report.insufficient_data),
    )
    return report
