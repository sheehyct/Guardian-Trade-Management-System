"""Tests for TradeLogger and CompletedTrade."""

import csv
import json
from datetime import datetime

import pytest

from guardian.exit_manager import ExitBracket
from guardian.trade_logger import CompletedTrade, TradeLogger, build_completed_trade


def _make_trade(
    symbol="SPY260220C00600000",
    pnl_dollars=100.0,
    pnl_percent=0.20,
    exit_reason="profit_target",
    **overrides,
) -> CompletedTrade:
    """Helper to create a CompletedTrade with sensible defaults."""
    defaults = dict(
        symbol=symbol,
        entry_time=datetime(2026, 2, 22, 14, 30, 0),
        entry_price=5.00,
        exit_time=datetime(2026, 2, 22, 15, 0, 0),
        exit_price=6.00,
        quantity=1,
        direction="CALL",
        exit_reason=exit_reason,
        pnl_dollars=pnl_dollars,
        pnl_percent=pnl_percent,
        hold_duration_seconds=1800,
        profit_target_price=6.00,
        stop_loss_price=4.50,
    )
    defaults.update(overrides)
    return CompletedTrade(**defaults)


class TestRecordTrade:
    def test_record_and_retrieve(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        logger = TradeLogger(journal)
        trade = _make_trade()

        logger.record_trade(trade)

        assert len(logger._trades) == 1
        assert logger._trades[0].symbol == "SPY260220C00600000"
        assert logger._trades[0].pnl_dollars == 100.0

    def test_record_multiple_trades(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        logger = TradeLogger(journal)

        logger.record_trade(_make_trade(symbol="AAPL260220C00200000", pnl_dollars=50.0))
        logger.record_trade(_make_trade(symbol="TSLA260220P00300000", pnl_dollars=-30.0))

        assert len(logger._trades) == 2


class TestSummaryStats:
    def test_empty_returns_empty_dict(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        logger = TradeLogger(journal)

        stats = logger.get_summary_stats()

        assert stats == {}

    def test_stats_with_wins_and_losses(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        logger = TradeLogger(journal)

        logger.record_trade(
            _make_trade(pnl_dollars=100.0, pnl_percent=0.20, exit_reason="profit_target")
        )
        logger.record_trade(
            _make_trade(pnl_dollars=200.0, pnl_percent=0.40, exit_reason="profit_target")
        )
        logger.record_trade(
            _make_trade(pnl_dollars=-50.0, pnl_percent=-0.10, exit_reason="stop_loss")
        )

        stats = logger.get_summary_stats()

        assert stats["total_trades"] == 3
        assert stats["win_rate"] == pytest.approx(2 / 3)
        assert stats["total_pnl"] == pytest.approx(250.0)
        assert stats["avg_win"] == pytest.approx(150.0)
        assert stats["avg_loss"] == pytest.approx(-50.0)
        assert stats["largest_win"] == pytest.approx(200.0)
        assert stats["largest_loss"] == pytest.approx(-50.0)
        assert stats["avg_hold_seconds"] == pytest.approx(1800.0)
        assert stats["exits_by_reason"]["profit_target"] == 2
        assert stats["exits_by_reason"]["stop_loss"] == 1


class TestExportCSV:
    def test_export_tradesviz_csv(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        logger = TradeLogger(journal)

        logger.record_trade(_make_trade())
        logger.record_trade(
            _make_trade(
                symbol="AAPL260220P00200000",
                direction="PUT",
                pnl_dollars=-25.0,
                exit_reason="stop_loss",
            )
        )

        csv_path = tmp_path / "export.csv"
        logger.export_tradesviz_csv(csv_path)

        with open(csv_path, newline="") as f:
            reader = csv.reader(f)
            rows = list(reader)

        # Header + 2 paired rows (entry+exit) per trade = 5 rows total
        assert len(rows) == 5
        assert rows[0] == [
            "Date/Time",
            "Symbol",
            "Action",
            "Quantity",
            "Price",
            "PnL",
            "Notes",
        ]
        # First trade entry row
        assert rows[1][1] == "SPY260220C00600000"
        assert rows[1][2] == "BUY"
        assert rows[1][6] == "direction=CALL"
        # First trade exit row
        assert rows[2][1] == "SPY260220C00600000"
        assert rows[2][2] == "SELL"
        assert rows[2][5] == "100.00"
        assert rows[2][6] == "exit=profit_target"
        # Second trade entry row
        assert rows[3][1] == "AAPL260220P00200000"
        assert rows[3][6] == "direction=PUT"
        # Second trade exit row
        assert rows[4][2] == "SELL"
        assert rows[4][5] == "-25.00"
        assert rows[4][6] == "exit=stop_loss"


class TestPersistence:
    def test_save_and_reload(self, tmp_path):
        journal = tmp_path / "journal.jsonl"

        # First logger: record trades
        logger1 = TradeLogger(journal)
        logger1.record_trade(_make_trade(pnl_dollars=100.0))
        logger1.record_trade(_make_trade(pnl_dollars=-50.0, exit_reason="stop_loss"))

        # Second logger: load from same file
        logger2 = TradeLogger(journal)

        assert len(logger2._trades) == 2
        assert logger2._trades[0].pnl_dollars == 100.0
        assert logger2._trades[1].pnl_dollars == -50.0
        # Verify datetime round-tripping
        assert logger2._trades[0].entry_time == datetime(2026, 2, 22, 14, 30, 0)

    def test_corrupt_file_handled_gracefully(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        journal.write_text("NOT VALID JSON {{{{")

        # Should not raise, should start with empty list
        logger = TradeLogger(journal)

        assert len(logger._trades) == 0

    def test_missing_file_handled_gracefully(self, tmp_path):
        journal = tmp_path / "nonexistent" / "journal.jsonl"

        logger = TradeLogger(journal)

        assert len(logger._trades) == 0

    def test_load_old_journal_without_scorecard_fields(self, tmp_path):
        """Journals from before V3 (no profile_key/vix fields) should load."""
        journal = tmp_path / "journal.jsonl"
        old_record = {
            "symbol": "SPY260220C00600000",
            "entry_time": "2026-02-22T14:30:00",
            "entry_price": 5.00,
            "exit_time": "2026-02-22T15:00:00",
            "exit_price": 6.00,
            "quantity": 1,
            "direction": "CALL",
            "exit_reason": "profit_target",
            "pnl_dollars": 100.0,
            "pnl_percent": 0.20,
            "hold_duration_seconds": 1800,
            "profit_target_price": 6.00,
            "stop_loss_price": 4.50,
            "mfe_price": None,
            "mae_price": None,
            "mfe_pct": None,
            "mae_pct": None,
        }
        journal.write_text(json.dumps(old_record) + "\n")

        logger = TradeLogger(journal)
        assert len(logger._trades) == 1
        trade = logger._trades[0]
        assert trade.profile_key is None
        assert trade.vix_regime is None
        assert trade.vix_at_entry is None
        assert trade.pnl_dollars == 100.0


class TestBuildCompletedTrade:
    """Tests for the build_completed_trade factory function."""

    def _make_bracket(self, **overrides):
        defaults = dict(
            position_symbol="SPY260301C00610000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            profit_order_id=100001,
            stop_order_id=100002,
            profile_key="index_etf_call_cheap",
            vix_regime="normal",
            vix_at_entry=16.5,
            status="active",
            mfe_price=6.50,
            mae_price=4.20,
            mfe_pct=0.30,
            mae_pct=-0.16,
            created_at=datetime(2026, 3, 1, 14, 30, 0),
        )
        defaults.update(overrides)
        return ExitBracket(**defaults)

    def test_profit_target_exit(self):
        """Exit via profit order populates correctly."""
        bracket = self._make_bracket()
        event = {
            "id": 100001,  # profit order
            "avg_fill_price": 6.00,
            "transaction_date": "2026-03-01T15:00:00.000Z",
            "option_symbol": "SPY260301C00610000",
        }

        trade = build_completed_trade(bracket, event)

        assert trade.symbol == "SPY260301C00610000"
        assert trade.exit_reason == "profit_target"
        assert trade.exit_price == 6.00
        assert trade.entry_price == 5.00
        assert trade.pnl_dollars == 100.0  # (6-5) * 1 * 100
        assert trade.pnl_percent == 0.20
        assert trade.direction == "CALL"
        assert trade.profile_key == "index_etf_call_cheap"
        assert trade.vix_regime == "normal"
        assert trade.vix_at_entry == 16.5
        assert trade.mfe_price == 6.50
        assert trade.mae_price == 4.20

    def test_stop_loss_exit(self):
        """Exit via stop order correctly identified."""
        bracket = self._make_bracket()
        event = {
            "id": 100002,  # stop order
            "avg_fill_price": 4.50,
            "transaction_date": "2026-03-01T14:45:00.000Z",
        }

        trade = build_completed_trade(bracket, event)

        assert trade.exit_reason == "stop_loss"
        assert trade.exit_price == 4.50
        assert trade.pnl_dollars == -50.0  # (4.50-5.00) * 1 * 100

    def test_unknown_exit_reason(self):
        """Unrecognized order ID → exit_reason='unknown'."""
        bracket = self._make_bracket()
        event = {"id": 999999, "avg_fill_price": 5.50}

        trade = build_completed_trade(bracket, event)

        assert trade.exit_reason == "unknown"

    def test_put_direction_detected(self):
        """OCC symbol with P detected as PUT."""
        bracket = self._make_bracket(position_symbol="SPY260301P00590000")
        event = {"id": 100001, "avg_fill_price": 6.00}

        trade = build_completed_trade(bracket, event)

        assert trade.direction == "PUT"

    def test_mfe_mae_carried_from_bracket(self):
        """MFE/MAE fields from PriceMonitor are preserved."""
        bracket = self._make_bracket(
            mfe_price=7.00,
            mae_price=3.50,
            mfe_pct=0.40,
            mae_pct=-0.30,
        )
        event = {"id": 100001, "avg_fill_price": 6.00}

        trade = build_completed_trade(bracket, event)

        assert trade.mfe_price == 7.00
        assert trade.mae_price == 3.50
        assert trade.mfe_pct == 0.40
        assert trade.mae_pct == -0.30

    def test_no_mfe_mae_when_not_tracked(self):
        """Brackets without PriceMonitor data have None MFE/MAE."""
        bracket = self._make_bracket(
            mfe_price=None,
            mae_price=None,
            mfe_pct=None,
            mae_pct=None,
        )
        event = {"id": 100001, "avg_fill_price": 6.00}

        trade = build_completed_trade(bracket, event)

        assert trade.mfe_price is None
        assert trade.mae_price is None

    def test_scorecard_fields_roundtrip_through_journal(self, tmp_path):
        """New scorecard fields survive save/load cycle."""
        bracket = self._make_bracket()
        event = {
            "id": 100001,
            "avg_fill_price": 6.00,
            "transaction_date": "2026-03-01T15:00:00.000Z",
        }
        trade = build_completed_trade(bracket, event)

        journal_path = tmp_path / "journal.jsonl"
        logger1 = TradeLogger(journal_path)
        logger1.record_trade(trade)

        logger2 = TradeLogger(journal_path)
        loaded = logger2._trades[0]
        assert loaded.profile_key == "index_etf_call_cheap"
        assert loaded.vix_regime == "normal"
        assert loaded.vix_at_entry == 16.5
        assert loaded.mfe_price == 6.50
        assert loaded.mae_price == 4.20

    def test_multiple_quantity(self):
        """P&L correctly scales with quantity."""
        bracket = self._make_bracket(entry_quantity=3)
        event = {"id": 100001, "avg_fill_price": 6.00}

        trade = build_completed_trade(bracket, event)

        assert trade.pnl_dollars == 300.0  # (6-5) * 3 * 100
        assert trade.quantity == 3

    def test_trailing_stop_exit_reason(self):
        """Exit via trailing_stop_order_id detected as 'trailing_stop'."""
        bracket = self._make_bracket(
            trailing_stop_active=True,
            trailing_stop_price=5.10,
            trailing_stop_order_id=300001,
        )
        event = {
            "id": 300001,  # trailing stop order
            "avg_fill_price": 5.10,
            "transaction_date": "2026-03-01T15:30:00.000Z",
        }

        trade = build_completed_trade(bracket, event)

        assert trade.exit_reason == "trailing_stop"
        assert trade.trailing_stop_active is True
        assert trade.trailing_stop_price == 5.10

    def test_trailing_stop_fields_carried_to_trade(self):
        """trailing_stop_active and trailing_stop_price should be on CompletedTrade."""
        bracket = self._make_bracket(
            trailing_stop_active=True,
            trailing_stop_price=4.68,
        )
        event = {"id": 100001, "avg_fill_price": 6.00}

        trade = build_completed_trade(bracket, event)

        assert trade.trailing_stop_active is True
        assert trade.trailing_stop_price == 4.68

    def test_no_trailing_stop_fields_when_inactive(self):
        """Brackets without trailing should have default trailing fields."""
        bracket = self._make_bracket()
        event = {"id": 100001, "avg_fill_price": 6.00}

        trade = build_completed_trade(bracket, event)

        assert trade.trailing_stop_active is False
        assert trade.trailing_stop_price is None

    def test_trailing_stop_priority_over_profit_target(self):
        """trailing_stop_order_id should be checked before profit_order_id."""
        bracket = self._make_bracket(
            profit_order_id=300001,  # Same ID as trailing stop
            trailing_stop_order_id=300001,
        )
        event = {"id": 300001, "avg_fill_price": 5.10}

        trade = build_completed_trade(bracket, event)

        # trailing_stop checked first
        assert trade.exit_reason == "trailing_stop"
