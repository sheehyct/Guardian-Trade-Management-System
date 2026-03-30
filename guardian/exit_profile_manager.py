"""
Loads per-category exit profiles from config/exit_profiles.yaml.

Provides a fallback chain: exact key -> asset_type -> "default" -> None.
When None is returned, callers fall back to config.exit_rules (V1 behavior).
"""

import logging
from pathlib import Path

import yaml

from guardian.trade_classifier import TradeCategory

logger = logging.getLogger("guardian.profiles")

DEFAULT_PROFILES_PATH = Path(__file__).parent.parent / "config" / "exit_profiles.yaml"


class ExitProfileManager:
    """Loads and serves per-category exit profiles."""

    def __init__(self, profiles_path: Path | None = None):
        self._profiles: dict[str, dict] = {}
        self._vix_regimes: dict[str, dict[str, dict]] = {}
        path = profiles_path or DEFAULT_PROFILES_PATH

        try:
            with open(path) as f:
                data = yaml.safe_load(f)
        except FileNotFoundError:
            logger.warning("Exit profiles not found at %s — using V1 defaults", path)
            return
        except Exception:
            logger.warning(
                "Failed to load exit profiles from %s — using V1 defaults",
                path,
                exc_info=True,
            )
            return

        if not isinstance(data, dict) or "profiles" not in data:
            logger.warning("Exit profiles YAML missing 'profiles' key — using V1 defaults")
            return

        profiles = data["profiles"]
        if not isinstance(profiles, dict):
            logger.warning("Exit profiles 'profiles' is not a mapping — using V1 defaults")
            return

        self._profiles = profiles
        logger.info(
            "Loaded %d exit profiles: %s",
            len(self._profiles),
            list(self._profiles.keys()),
        )

        vix_regimes = data.get("vix_regimes")
        if isinstance(vix_regimes, dict):
            self._vix_regimes = vix_regimes
            logger.info(
                "Loaded VIX regime overrides: %s",
                list(self._vix_regimes.keys()),
            )

    def get_profile(self, category: TradeCategory, regime: str | None = None) -> dict | None:
        """Look up exit parameters for a trade category, optionally adjusted for VIX regime.

        Lookup chain:
          1. vix_regimes[regime][category.key]  (if regime is elevated/dangerous/crisis)
          2. vix_regimes[regime][category.asset_type]
          3. profiles[category.key]  (base profile -- always checked)
          4. profiles[category.asset_type]
          5. profiles["default"]
          6. None

        Regime overrides are MERGED with the base profile so unspecified
        fields inherit from the base. This allows sparse regime overrides.
        """
        # Always resolve the base profile first
        base = self._get_base_profile(category)

        # Check for regime override
        if regime and regime not in ("low", "normal") and regime in self._vix_regimes:
            regime_profiles = self._vix_regimes[regime]
            override = regime_profiles.get(category.key) or regime_profiles.get(category.asset_type)
            if override and base:
                merged = {**base, **override}
                return merged
            elif override:
                return override

        return base

    def _get_base_profile(self, category: TradeCategory) -> dict | None:
        """Original fallback chain: exact key -> asset_type -> default -> None."""
        profile = self._profiles.get(category.key)
        if profile is not None:
            return profile

        profile = self._profiles.get(category.asset_type)
        if profile is not None:
            return profile

        profile = self._profiles.get("default")
        if profile is not None:
            return profile

        return None

    @property
    def is_loaded(self) -> bool:
        return len(self._profiles) > 0

    @property
    def profile_count(self) -> int:
        return len(self._profiles)

    @property
    def profile_names(self) -> list[str]:
        return list(self._profiles.keys())

    @property
    def regime_names(self) -> list[str]:
        return list(self._vix_regimes.keys())

    @property
    def has_regime_overrides(self) -> bool:
        return len(self._vix_regimes) > 0
