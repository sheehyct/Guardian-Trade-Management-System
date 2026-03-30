"""Shared test fixtures for GUARDIAN test suite."""

from pathlib import Path

import pytest

from guardian.config import ExitRules, GuardianConfig, TradierConfig


@pytest.fixture
def tradier_config():
    """Tradier config for sandbox testing."""
    return TradierConfig(
        api_token="test-token-123",
        account_id="TEST123",
        sandbox=True,
    )


@pytest.fixture
def exit_rules():
    """Default V1 exit rules."""
    return ExitRules()


@pytest.fixture
def guardian_config(tradier_config, exit_rules, tmp_path):
    """Full GUARDIAN config with temp paths for testing."""
    return GuardianConfig(
        tradier=tradier_config,
        exit_rules=exit_rules,
        log_dir=tmp_path / "logs",
        state_file=tmp_path / "guardian_state.json",
        trade_journal_path=tmp_path / "trade_journal.json",
        dry_run=False,
    )


@pytest.fixture
def dry_run_config(guardian_config):
    """GUARDIAN config with dry-run enabled."""
    return guardian_config.model_copy(update={"dry_run": True})


@pytest.fixture
def mock_fill_event():
    """Sample Tradier fill event from WebSocket."""
    return {
        "id": 12345,
        "event": "order",
        "type": "market",
        "status": "filled",
        "symbol": "SPY",
        "option_symbol": "SPY260220C00600000",
        "side": "buy_to_open",
        "price": 5.00,
        "avg_fill_price": 5.00,
        "exec_quantity": 1.0,
        "remaining_quantity": 0.0,
        "transaction_date": "2026-02-22T14:30:00.000Z",
        "create_date": "2026-02-22T14:30:00.000Z",
        "account": "TEST123",
    }


@pytest.fixture
def mock_oco_response():
    """Sample Tradier OCO POST response (parent order only, no legs)."""
    return {
        "order": {
            "id": 99999,
            "status": "ok",
            "partner_id": "3a8bbee6-d471-4b59-914d-81b3f5fc450c",
        }
    }


@pytest.fixture
def mock_oco_order_detail():
    """Sample Tradier GET order detail response (includes legs)."""
    return {
        "id": 99999,
        "status": "pending",
        "class": "oco",
        "leg": [
            {
                "id": 100001,
                "type": "limit",
                "symbol": "SPY",
                "option_symbol": "SPY260220C00600000",
                "side": "sell_to_close",
                "quantity": 1.0,
                "status": "pending",
                "price": 6.00,
            },
            {
                "id": 100002,
                "type": "stop",
                "symbol": "SPY",
                "option_symbol": "SPY260220C00600000",
                "side": "sell_to_close",
                "quantity": 1.0,
                "status": "pending",
                "stop": 4.50,
            },
        ],
    }


@pytest.fixture
def mock_positions_response():
    """Sample Tradier positions API response."""
    return {
        "positions": {
            "position": [
                {
                    "cost_basis": 500.00,
                    "date_acquired": "2026-02-22T14:30:00.000Z",
                    "id": 1,
                    "quantity": 1.0,
                    "symbol": "SPY260220C00600000",
                },
            ]
        }
    }


@pytest.fixture
def mock_orders_response():
    """Sample Tradier orders API response."""
    return {
        "orders": {
            "order": [
                {
                    "id": 100001,
                    "type": "limit",
                    "symbol": "SPY",
                    "option_symbol": "SPY260220C00600000",
                    "side": "sell_to_close",
                    "quantity": 1.0,
                    "status": "pending",
                    "price": 6.00,
                    "class": "option",
                },
            ]
        }
    }
