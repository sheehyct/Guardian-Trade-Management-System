"""Tests for MFE/MAE statistical analysis engine."""

from datetime import datetime

import pytest

from guardian.mfe_mae_analyzer import (
    AnalysisReport,
    CategoryStats,
    ExitSuggestion,
    analyze_trades,
    compute_category_stats,
    suggest_exit_params,
)
from guardian.trade_classifier import TradeCategory
from guardian.tradesviz_importer import ImportedTrade


def _make_trade(
    pnl=100.0,
    mfe_pct=0.30,
    mae_pct=-0.05,
    etd_pct=0.10,
    entry_price=1.50,
    category_key="index_etf_call_cheap",
    hold_secs=3600.0,
) -> ImportedTrade:
    """Create a test trade with MFE/MAE data."""
    parts = category_key.rsplit("_", 1)
    if len(parts) == 2:
        asset_type, bucket = parts[0], parts[1]
    else:
        asset_type, bucket = category_key, "n/a"

    return ImportedTrade(
        symbol="SPY Jan 15, 2026 600.00 CALL",
        underlying="SPY",
        asset_type="stock_option",
        category=TradeCategory(asset_type=asset_type, price_bucket=bucket),
        open_date=datetime(2026, 1, 15, 15, 0),
        close_date=datetime(2026, 1, 15, 16, 0),
        position="long",
        direction="CALL",
        entry_price=entry_price,
        exit_price=entry_price + (pnl / 100),
        quantity=1.0,
        pnl_dollars=pnl,
        pnl_percent=pnl / (entry_price * 100),
        hold_duration_seconds=hold_secs,
        mfe_pct=mfe_pct,
        mae_pct=mae_pct,
        etd_pct=etd_pct,
        has_dashboard_data=True,
    )


def _make_trades(n: int, **kwargs) -> list[ImportedTrade]:
    """Create n identical test trades."""
    return [_make_trade(**kwargs) for _ in range(n)]


class TestComputeCategoryStats:
    def test_basic_stats(self):
        trades = _make_trades(25, pnl=100, mfe_pct=0.30, mae_pct=-0.05, etd_pct=0.10)
        stats = compute_category_stats("test", trades)

        assert stats is not None
        assert stats.total_trades == 25
        assert stats.trades_with_mfe == 25
        assert stats.win_rate == 1.0
        assert stats.mfe_median == 0.30

    def test_returns_none_without_mfe(self):
        trades = _make_trades(25, pnl=100)
        for t in trades:
            t.mfe_pct = None
            t.mae_pct = None
        stats = compute_category_stats("test", trades)
        assert stats is None

    def test_win_rate_calculation(self):
        winners = _make_trades(15, pnl=100)
        losers = _make_trades(10, pnl=-50)
        stats = compute_category_stats("test", winners + losers)
        assert abs(stats.win_rate - 0.60) < 0.01

    def test_winner_mae_p90(self):
        # All winners with small adverse excursion
        trades = _make_trades(30, pnl=100, mae_pct=-0.05)
        stats = compute_category_stats("test", trades)
        assert stats.winner_mae_p90 is not None
        assert stats.winner_mae_p90 == pytest.approx(0.05)

    def test_high_etd_detection(self):
        # All trades give back 15% (>10% threshold)
        trades = _make_trades(25, pnl=100, etd_pct=0.15)
        stats = compute_category_stats("test", trades)
        assert stats.pct_high_etd == 1.0

    def test_no_high_etd(self):
        # All trades give back only 5% (<10% threshold)
        trades = _make_trades(25, pnl=100, etd_pct=0.05)
        stats = compute_category_stats("test", trades)
        assert stats.pct_high_etd == 0.0


class TestSuggestExitParams:
    def test_keeps_current_when_close(self):
        """If suggested is within deadband of current, keep current."""
        stats = CategoryStats(
            category_key="test", total_trades=30, trades_with_mfe=30,
            win_rate=0.60, avg_pnl_dollars=50, avg_pnl_pct=0.10,
            total_pnl_dollars=1500, mfe_median=0.22, mfe_p25=0.10,
            mfe_p75=0.30, mae_median=-0.08, winner_mae_p90=0.09,
            etd_median=0.05, pct_high_etd=0.20, avg_hold_seconds=3600,
        )
        suggestion = suggest_exit_params(stats, current_target=0.20, current_stop=0.10)
        # MFE median=22% blended with P75=30% gives ~24%, within 5pp of 20%
        assert suggestion.suggested_profit_target == 0.20
        # Winner MAE P90=9% * 1.1 = 9.9%, within 3pp of 10%
        assert suggestion.suggested_stop_loss == 0.10

    def test_adjusts_when_data_warrants(self):
        stats = CategoryStats(
            category_key="test", total_trades=50, trades_with_mfe=50,
            win_rate=0.60, avg_pnl_dollars=50, avg_pnl_pct=0.10,
            total_pnl_dollars=2500, mfe_median=0.40, mfe_p25=0.20,
            mfe_p75=0.70, mae_median=-0.15, winner_mae_p90=0.30,
            etd_median=0.15, pct_high_etd=0.50, avg_hold_seconds=3600,
        )
        suggestion = suggest_exit_params(stats)
        # MFE blend: 0.40*0.7 + 0.70*0.3 = 0.49 -> suggested ~49%
        assert suggestion.suggested_profit_target > 0.20
        # Winner MAE P90=30% * 1.1 = 33% -> clamped in range
        assert suggestion.suggested_stop_loss > 0.10

    def test_clamps_extreme_values(self):
        stats = CategoryStats(
            category_key="test", total_trades=30, trades_with_mfe=30,
            win_rate=0.50, avg_pnl_dollars=0, avg_pnl_pct=0,
            total_pnl_dollars=0, mfe_median=2.0, mfe_p25=1.0,
            mfe_p75=3.0, mae_median=-0.50, winner_mae_p90=0.80,
            etd_median=0.50, pct_high_etd=0.80, avg_hold_seconds=3600,
        )
        suggestion = suggest_exit_params(stats)
        assert suggestion.suggested_profit_target <= 1.00
        assert suggestion.suggested_stop_loss <= 0.50

    def test_clamps_minimum_values(self):
        stats = CategoryStats(
            category_key="test", total_trades=30, trades_with_mfe=30,
            win_rate=0.80, avg_pnl_dollars=10, avg_pnl_pct=0.02,
            total_pnl_dollars=300, mfe_median=0.03, mfe_p25=0.01,
            mfe_p75=0.05, mae_median=-0.01, winner_mae_p90=0.02,
            etd_median=0.01, pct_high_etd=0.10, avg_hold_seconds=600,
        )
        suggestion = suggest_exit_params(stats)
        assert suggestion.suggested_profit_target >= 0.10
        assert suggestion.suggested_stop_loss >= 0.08

    def test_trailing_stop_suggested_when_high_etd(self):
        stats = CategoryStats(
            category_key="test", total_trades=30, trades_with_mfe=30,
            win_rate=0.60, avg_pnl_dollars=50, avg_pnl_pct=0.10,
            total_pnl_dollars=1500, mfe_median=0.30, mfe_p25=0.15,
            mfe_p75=0.50, mae_median=-0.10, winner_mae_p90=0.15,
            etd_median=0.12, pct_high_etd=0.50, avg_hold_seconds=3600,
        )
        suggestion = suggest_exit_params(stats)
        assert suggestion.suggest_trailing_stop is True
        assert suggestion.trailing_activation_pct is not None
        assert suggestion.trailing_distance_pct is not None

    def test_no_trailing_when_low_etd(self):
        stats = CategoryStats(
            category_key="test", total_trades=30, trades_with_mfe=30,
            win_rate=0.60, avg_pnl_dollars=50, avg_pnl_pct=0.10,
            total_pnl_dollars=1500, mfe_median=0.22, mfe_p25=0.10,
            mfe_p75=0.30, mae_median=-0.05, winner_mae_p90=0.08,
            etd_median=0.03, pct_high_etd=0.15, avg_hold_seconds=3600,
        )
        suggestion = suggest_exit_params(stats)
        assert suggestion.suggest_trailing_stop is False

    def test_confidence_levels(self):
        for n, expected in [(15, "low"), (25, "moderate"), (60, "high")]:
            stats = CategoryStats(
                category_key="test", total_trades=n, trades_with_mfe=n,
                win_rate=0.60, avg_pnl_dollars=50, avg_pnl_pct=0.10,
                total_pnl_dollars=50*n, mfe_median=0.30, mfe_p25=0.10,
                mfe_p75=0.50, mae_median=-0.10, winner_mae_p90=0.15,
                etd_median=0.10, pct_high_etd=0.40, avg_hold_seconds=3600,
            )
            suggestion = suggest_exit_params(stats)
            assert suggestion.confidence == expected


class TestAnalyzeTrades:
    def test_produces_report(self):
        trades = _make_trades(30, category_key="index_etf_call_cheap")
        report = analyze_trades(trades, min_sample=20)
        assert isinstance(report, AnalysisReport)
        assert report.total_trades == 30
        assert len(report.suggestions) == 1
        assert report.suggestions[0].category_key == "index_etf_call_cheap"

    def test_skips_small_categories(self):
        trades = _make_trades(5, category_key="rare_category")
        report = analyze_trades(trades, min_sample=20)
        assert len(report.suggestions) == 0
        assert len(report.insufficient_data) == 1

    def test_multiple_categories(self):
        t1 = _make_trades(25, category_key="index_etf_call_cheap")
        t2 = _make_trades(25, category_key="equity_put_cheap")
        report = analyze_trades(t1 + t2, min_sample=20)
        assert len(report.suggestions) == 2

    def test_summary_output(self):
        trades = _make_trades(30, category_key="index_etf_call_cheap")
        report = analyze_trades(trades, min_sample=20)
        summary = report.summary()
        assert "GUARDIAN" in summary
        assert "index_etf_call" in summary
