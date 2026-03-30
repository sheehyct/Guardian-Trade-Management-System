"""Tests for TradesViz CSV import and data merging."""

import csv
import tempfile
from pathlib import Path

import pytest

from guardian.tradesviz_importer import (
    ImportResult,
    ImportedTrade,
    _normalize_symbol,
    _option_direction,
    _parse_float,
    _parse_timestamp,
    import_trades,
    load_bulk_export,
    load_dashboard_export,
)


class TestParseHelpers:
    def test_parse_timestamp_with_offset(self):
        ts = _parse_timestamp("2026-02-25T16:19:43+0000")
        assert ts.year == 2026
        assert ts.month == 2
        assert ts.hour == 16

    def test_parse_timestamp_iso_format(self):
        ts = _parse_timestamp("2026-02-25T16:19:43+00:00")
        assert ts.year == 2026

    def test_parse_float_valid(self):
        assert _parse_float("3.14") == 3.14
        assert _parse_float("-100.5") == -100.5
        assert _parse_float("0") == 0.0

    def test_parse_float_empty(self):
        assert _parse_float("") is None
        assert _parse_float("  ") is None

    def test_parse_float_na(self):
        assert _parse_float("N/A") is None
        assert _parse_float("na") is None
        assert _parse_float("null") is None

    def test_normalize_symbol(self):
        assert _normalize_symbol("  SPY Feb 24, 2026 600.00 CALL  ") == "SPY Feb 24, 2026 600.00 CALL"
        assert _normalize_symbol("AAPL") == "AAPL"

    def test_option_direction(self):
        assert _option_direction("SPY Feb 24, 2026 600.00 CALL") == "CALL"
        assert _option_direction("QQQ Dec 16, 2025 609.00 PUT") == "PUT"
        assert _option_direction("AAPL") == "LONG"


def _write_csv(path: Path, headers: list[str], rows: list[list]):
    """Helper to write a test CSV file."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for row in rows:
            writer.writerow(row)


BULK_HEADERS = [
    "trading_account_id", "open_date", "last_execution_date", "close_date",
    "symbol", "trade_position", "currency", "underlying", "asset_type",
    "open_price", "close_price", "base_gross_pnl", "base_net_pnl",
    "total_quantity", "total_buy_quantity", "total_sell_quantity",
    "remaining_quantity", "total_executions", "total_duration",
    "total_commission", "total_fees", "stop_loss", "profit_target",
    "tags", "notes",
]

DASHBOARD_HEADERS = [
    "Symbol", "Open Timestamp", "Close Timestamp", "Position", "PnL",
    "Best Exit PnL", "Exit Efficiency", "Best Exit Timestamp",
    "Price MAE", "Price MFE", "Max Running PnL", "Min Running PnL",
    "Strikes", "Expiries",
]


@pytest.fixture
def bulk_csv(tmp_path):
    path = tmp_path / "bulk.csv"
    _write_csv(path, BULK_HEADERS, [
        [
            "Schwab", "2026-01-15T15:00:00+0000", "2026-01-15T16:00:00+0000",
            "2026-01-15 16:00:00", "SPY Jan 15, 2026 600.00 CALL", "long",
            "USD", "SPY", "stock_option", "2.50", "3.50", "100.0", "100.0",
            "2.0", "1.0", "1.0", "0.0", "2", "3600.0", "0.0", "0.0",
            "N/A", "N/A", "", "",
        ],
        [
            "Schwab", "2026-01-16T14:00:00+0000", "2026-01-16T15:30:00+0000",
            "2026-01-16 15:30:00", "AAPL", "long",
            "USD", "AAPL", "stock", "150.00", "155.00", "500.0", "500.0",
            "200.0", "100.0", "100.0", "0.0", "2", "5400.0", "0.0", "0.0",
            "N/A", "N/A", "", "",
        ],
    ])
    return path


@pytest.fixture
def dashboard_csv(tmp_path):
    path = tmp_path / "dashboard.csv"
    _write_csv(path, DASHBOARD_HEADERS, [
        [
            "SPY Jan 15, 2026 600.00 CALL", "2026-01-15T15:00:00+00:00",
            "2026-01-15T16:00:00+00:00", "long", "100", "", "", "",
            "598.50", "603.20", "150", "-30", "600", "Jan-15-26",
        ],
    ])
    return path


class TestImportTrades:
    def test_bulk_only(self, bulk_csv):
        result = import_trades(bulk_path=bulk_csv)
        assert len(result.trades) == 2
        assert result.merged == 0
        assert result.bulk_only == 2

    def test_merged(self, bulk_csv, dashboard_csv):
        result = import_trades(bulk_path=bulk_csv, dashboard_path=dashboard_csv)
        assert len(result.trades) == 2

        # SPY call should have merged with dashboard data
        spy = [t for t in result.trades if "SPY" in t.symbol and "CALL" in t.symbol][0]
        assert spy.has_dashboard_data is True
        assert spy.price_mfe == 603.20
        assert spy.price_mae == 598.50
        assert spy.max_running_pnl == 150.0
        assert spy.min_running_pnl == -30.0
        assert spy.strike == 600.0
        assert spy.expiry == "Jan-15-26"

        # AAPL stock should be bulk-only (no dashboard match)
        aapl = [t for t in result.trades if "AAPL" in t.symbol][0]
        assert aapl.has_dashboard_data is False
        assert aapl.mfe_pct is None

    def test_option_cost_basis_uses_multiplier(self, bulk_csv, dashboard_csv):
        result = import_trades(bulk_path=bulk_csv, dashboard_path=dashboard_csv)
        spy = [t for t in result.trades if "SPY" in t.symbol and "CALL" in t.symbol][0]

        # cost_basis = entry_price * quantity * 100 = 2.50 * 1.0 * 100 = 250
        expected_mfe_pct = 150.0 / 250.0  # 0.60
        expected_mae_pct = -30.0 / 250.0  # -0.12
        assert abs(spy.mfe_pct - expected_mfe_pct) < 0.001
        assert abs(spy.mae_pct - expected_mae_pct) < 0.001

    def test_stock_cost_basis_no_multiplier(self, bulk_csv):
        result = import_trades(bulk_path=bulk_csv)
        aapl = [t for t in result.trades if "AAPL" in t.symbol][0]

        # cost_basis = 150.00 * 100.0 * 1 = 15000
        # pnl_percent = 500.0 / 15000.0
        assert abs(aapl.pnl_percent - 500.0 / 15000.0) < 0.001

    def test_classification(self, bulk_csv, dashboard_csv):
        result = import_trades(bulk_path=bulk_csv, dashboard_path=dashboard_csv)
        spy = [t for t in result.trades if "SPY" in t.symbol and "CALL" in t.symbol][0]
        assert spy.category.asset_type == "index_etf_call"
        assert spy.category.price_bucket == "moderate"  # $2.50 entry

        aapl = [t for t in result.trades if "AAPL" in t.symbol][0]
        assert aapl.category.asset_type == "equity_shares"

    def test_etd_calculation(self, bulk_csv, dashboard_csv):
        result = import_trades(bulk_path=bulk_csv, dashboard_path=dashboard_csv)
        spy = [t for t in result.trades if "SPY" in t.symbol and "CALL" in t.symbol][0]

        # ETD = (max_running_pnl - pnl) / cost_basis = (150 - 100) / 250 = 0.20
        assert abs(spy.etd_pct - 0.20) < 0.001


class TestImportResult:
    def test_summary(self):
        result = ImportResult(
            total_bulk=10,
            total_dashboard=8,
            merged=7,
            bulk_only=3,
        )
        s = result.summary()
        assert "10" in s
        assert "7" in s

    def test_with_mfe_mae_count(self):
        t1 = ImportedTrade(
            symbol="A", underlying="A", asset_type="stock",
            category=None, open_date=None, close_date=None,
            position="long", direction="LONG", entry_price=1.0,
            exit_price=1.0, quantity=1, pnl_dollars=0, pnl_percent=0,
            hold_duration_seconds=0, mfe_pct=0.1,
        )
        t2 = ImportedTrade(
            symbol="B", underlying="B", asset_type="stock",
            category=None, open_date=None, close_date=None,
            position="long", direction="LONG", entry_price=1.0,
            exit_price=1.0, quantity=1, pnl_dollars=0, pnl_percent=0,
            hold_duration_seconds=0,
        )
        result = ImportResult(trades=[t1, t2])
        assert result.with_mfe_mae == 1
