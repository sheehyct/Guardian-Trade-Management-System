"""
Integration test fixtures for Tradier sandbox testing.

These fixtures provide real (non-mocked) connections to the Tradier sandbox API.
Tests using these fixtures require valid credentials in .env.
"""

from pathlib import Path

import pytest
from dotenv import dotenv_values

from guardian.config import GuardianConfig, TradierConfig
from guardian.tradier_client import TradierClient

# Path to .env in project root
_ENV_PATH = Path(__file__).parent.parent.parent / ".env"

# Template placeholder values that indicate credentials are not configured
_PLACEHOLDER_VALUES = {"your_api_token_here", "your_account_id_here", ""}


def _check_dotenv_credentials() -> bool:
    """Check if .env contains real (non-placeholder) Tradier sandbox credentials."""
    if not _ENV_PATH.exists():
        return False
    values = dotenv_values(_ENV_PATH)
    token = values.get("TRADIER_API_TOKEN", "")
    account = values.get("TRADIER_ACCOUNT_ID", "")
    return token not in _PLACEHOLDER_VALUES and account not in _PLACEHOLDER_VALUES


# Decorator for tests that require real sandbox credentials
skip_no_credentials = pytest.mark.skipif(
    not _check_dotenv_credentials(),
    reason="Tradier sandbox credentials not configured in .env",
)


@pytest.fixture
def live_tradier_config() -> TradierConfig:
    """Real TradierConfig loaded from .env (sandbox mode)."""
    values = dotenv_values(_ENV_PATH)
    return TradierConfig(
        api_token=values["TRADIER_API_TOKEN"],
        account_id=values["TRADIER_ACCOUNT_ID"],
        sandbox=True,
    )


@pytest.fixture
def live_guardian_config(live_tradier_config) -> GuardianConfig:
    """Full GuardianConfig with real sandbox credentials."""
    return GuardianConfig(
        tradier=live_tradier_config,
        dry_run=False,
    )


@pytest.fixture
async def live_client(live_tradier_config) -> TradierClient:
    """Async TradierClient connected to the real sandbox API."""
    async with TradierClient(live_tradier_config) as client:
        yield client
