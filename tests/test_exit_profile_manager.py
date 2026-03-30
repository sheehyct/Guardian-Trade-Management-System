"""Tests for ExitProfileManager YAML loading and fallback chain."""

import pytest

from guardian.exit_profile_manager import ExitProfileManager
from guardian.trade_classifier import TradeCategory


@pytest.fixture
def real_profiles():
    """Load from the real config/exit_profiles.yaml."""
    return ExitProfileManager()


@pytest.fixture
def empty_profiles(tmp_path):
    """Profiles from an empty YAML file."""
    p = tmp_path / "empty.yaml"
    p.write_text("")
    return ExitProfileManager(profiles_path=p)


@pytest.fixture
def corrupt_profiles(tmp_path):
    """Profiles from a corrupt YAML file."""
    p = tmp_path / "corrupt.yaml"
    p.write_text("{{{NOT VALID YAML")
    return ExitProfileManager(profiles_path=p)


@pytest.fixture
def missing_key_profiles(tmp_path):
    """YAML without 'profiles' key."""
    p = tmp_path / "no_key.yaml"
    p.write_text("something_else:\n  foo: bar\n")
    return ExitProfileManager(profiles_path=p)


class TestLoadRealProfiles:
    def test_is_loaded(self, real_profiles):
        assert real_profiles.is_loaded is True

    def test_profile_count(self, real_profiles):
        assert real_profiles.profile_count >= 8  # 7 categories + default

    def test_profile_names_include_key_categories(self, real_profiles):
        names = real_profiles.profile_names
        assert "index_etf_call_cheap" in names
        assert "equity_shares" in names
        assert "default" in names

    def test_index_etf_call_cheap_values(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat)
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30
        assert profile["stop_loss_pct"] == 0.50


class TestLoadEdgeCases:
    def test_missing_file_returns_empty(self, tmp_path):
        mgr = ExitProfileManager(profiles_path=tmp_path / "nonexistent.yaml")
        assert mgr.is_loaded is False
        assert mgr.profile_count == 0

    def test_corrupt_yaml_returns_empty(self, corrupt_profiles):
        assert corrupt_profiles.is_loaded is False

    def test_empty_yaml_returns_empty(self, empty_profiles):
        assert empty_profiles.is_loaded is False

    def test_missing_profiles_key(self, missing_key_profiles):
        assert missing_key_profiles.is_loaded is False


class TestFallbackChain:
    def test_exact_key_match(self, real_profiles):
        """'index_etf_call_cheap' should match the exact profile."""
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat)
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30

    def test_asset_type_fallback(self, real_profiles):
        """'equity_shares' with n/a bucket should match via asset_type key."""
        cat = TradeCategory(asset_type="equity_shares", price_bucket="n/a")
        profile = real_profiles.get_profile(cat)
        assert profile is not None
        assert profile["profit_target_pct"] == 0.10

    def test_default_fallback(self, real_profiles):
        """Unknown category should fall back to 'default'."""
        cat = TradeCategory(asset_type="crypto_future", price_bucket="expensive")
        profile = real_profiles.get_profile(cat)
        assert profile is not None
        assert profile["profit_target_pct"] == 0.20  # default profile value

    def test_no_profiles_returns_none(self, empty_profiles):
        """Empty manager returns None for any lookup."""
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        assert empty_profiles.get_profile(cat) is None


class TestRegimeOverrides:
    """Tests for VIX regime-aware profile lookup."""

    def test_regime_elevated_returns_override(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="elevated")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.20
        assert profile["stop_loss_pct"] == 0.40

    def test_regime_elevated_returns_override_put(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_put", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="elevated")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.20
        assert profile["stop_loss_pct"] == 0.40

    def test_regime_dangerous_returns_override(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="dangerous")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.15
        assert profile["stop_loss_pct"] == 0.35

    def test_regime_crisis_returns_override(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="crisis")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.15
        assert profile["stop_loss_pct"] == 0.30

    def test_regime_normal_returns_base_profile(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="normal")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30  # base value, not overridden

    def test_regime_low_returns_base_profile(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="low")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30

    def test_regime_none_returns_base_profile(self, real_profiles):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat)
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30

    def test_regime_override_merges_with_base(self, real_profiles):
        """Regime override should retain base fields like trailing_stop_enabled."""
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="elevated")
        assert profile is not None
        # Overridden fields
        assert profile["profit_target_pct"] == 0.20
        assert profile["stop_loss_pct"] == 0.40
        # Inherited from base
        assert profile["trailing_stop_enabled"] is True
        assert profile["trailing_stop_activation_pct"] == 0.10
        assert profile["sample_size"] == 65

    def test_regime_no_override_for_equity(self, real_profiles):
        """Equity categories have no regime override -- should return base."""
        cat = TradeCategory(asset_type="equity_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="elevated")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30  # base equity_call_cheap value

    def test_regime_fallback_unknown_regime(self, real_profiles):
        """Unknown regime string falls through to base profile."""
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        profile = real_profiles.get_profile(cat, regime="apocalypse")
        assert profile is not None
        assert profile["profit_target_pct"] == 0.30

    def test_has_regime_overrides_property(self, real_profiles):
        assert real_profiles.has_regime_overrides is True

    def test_regime_names_property(self, real_profiles):
        assert real_profiles.regime_names == ["elevated", "dangerous", "crisis"]
