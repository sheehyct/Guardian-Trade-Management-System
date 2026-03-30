"""
VIX regime monitor. Polls VIX level periodically and classifies
the current volatility regime for exit parameter adjustment.
"""

import asyncio
import logging
from datetime import datetime
from enum import Enum

from guardian.config import GuardianConfig

logger = logging.getLogger("guardian.vix")


class VixRegime(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    ELEVATED = "elevated"
    DANGEROUS = "dangerous"
    CRISIS = "crisis"


class VixMonitor:
    """Periodically polls VIX and classifies the current regime."""

    def __init__(self, tradier_client, config: GuardianConfig, health_check=None):
        self._client = tradier_client
        self._config = config.vix
        self._health_check = health_check
        self._current_regime: VixRegime = VixRegime.NORMAL
        self._current_vix: float | None = None
        self._last_update: datetime | None = None
        self._running = False
        self._poll_task: asyncio.Task | None = None

    @property
    def current_regime(self) -> VixRegime:
        return self._current_regime

    @property
    def current_vix(self) -> float | None:
        return self._current_vix

    @property
    def last_update(self) -> datetime | None:
        return self._last_update

    def classify(self, vix_level: float) -> VixRegime:
        """Classify a VIX level into a regime. Pure function."""
        if vix_level < self._config.low_max:
            return VixRegime.LOW
        elif vix_level < self._config.normal_max:
            return VixRegime.NORMAL
        elif vix_level < self._config.elevated_max:
            return VixRegime.ELEVATED
        elif vix_level < self._config.dangerous_max:
            return VixRegime.DANGEROUS
        else:
            return VixRegime.CRISIS

    async def poll_once(self) -> VixRegime:
        """Fetch current VIX quote and classify regime."""
        quote = await self._client.get_quote("VIX")
        vix_level = float(quote.get("last", 0.0))

        prev_regime = self._current_regime
        self._current_vix = vix_level
        self._current_regime = self.classify(vix_level)
        self._last_update = datetime.now()

        if self._current_regime != prev_regime:
            logger.info(
                "VIX regime changed: %s -> %s (VIX=%.2f)",
                prev_regime.value, self._current_regime.value, vix_level,
            )
        else:
            logger.debug(
                "VIX poll: %.2f (%s)", vix_level, self._current_regime.value,
            )

        if self._health_check:
            try:
                self._health_check.update(
                    vix_level=vix_level,
                    vix_regime=self._current_regime.value,
                )
            except Exception:
                pass

        return self._current_regime

    def snapshot(self) -> dict:
        """Return current VIX state for embedding in trade records."""
        return {
            "vix_level": self._current_vix,
            "vix_regime": self._current_regime.value if self._current_regime else None,
            "vix_last_update": self._last_update.isoformat() if self._last_update else None,
        }

    async def start(self):
        """Perform initial poll and start background polling loop."""
        if not self._config.enabled:
            logger.info("VIX monitoring disabled")
            return

        try:
            await self.poll_once()
            logger.info(
                "VIX monitor started: VIX=%.2f, regime=%s",
                self._current_vix or 0.0,
                self._current_regime.value,
            )
        except Exception:
            logger.warning(
                "Initial VIX poll failed -- starting with default regime (%s)",
                self._current_regime.value,
                exc_info=True,
            )

        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self):
        """Background polling loop."""
        while self._running:
            await asyncio.sleep(self._config.poll_interval_seconds)
            if not self._running:
                break
            try:
                await self.poll_once()
            except Exception:
                logger.warning(
                    "VIX poll failed -- retaining regime %s (VIX=%.2f)",
                    self._current_regime.value,
                    self._current_vix or 0.0,
                    exc_info=True,
                )

    async def stop(self):
        """Stop background polling."""
        self._running = False
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        logger.info("VIX monitor stopped")
