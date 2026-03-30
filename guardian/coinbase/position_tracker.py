"""
Atomic JSON state persistence for Coinbase futures ratchet brackets.

Uses the same write-to-tmp + os.replace pattern as the Tradier PositionTracker
for crash-safe persistence.
"""

import json
import logging
import os
from pathlib import Path

from guardian.coinbase.models import RatchetBracket

logger = logging.getLogger("guardian.coinbase.tracker")


class CoinbasePositionTracker:
    """Manages in-memory position state with atomic disk persistence."""

    def __init__(self, state_file: Path):
        self.state_file = state_file
        self._positions: dict[str, RatchetBracket] = {}
        self._load_state()

    def add_position(self, bracket: RatchetBracket) -> None:
        """Track a new position."""
        self._positions[bracket.product_id] = bracket
        self._save_state()
        logger.info("Tracking position: %s %s @ %.4f", bracket.product_id, bracket.side,
                     bracket.entry_price)

    def remove_position(self, product_id: str) -> RatchetBracket | None:
        """Stop tracking a position. Returns the removed bracket or None."""
        bracket = self._positions.pop(product_id, None)
        if bracket is not None:
            self._save_state()
            logger.info("Removed position: %s", product_id)
        return bracket

    def get_position(self, product_id: str) -> RatchetBracket | None:
        """Get a tracked position by product_id."""
        return self._positions.get(product_id)

    def get_active_positions(self) -> list[RatchetBracket]:
        """Get all positions that are not closed."""
        return [b for b in self._positions.values() if b.status != "closed"]

    def get_all_positions(self) -> dict[str, RatchetBracket]:
        """Get all tracked positions (including closed)."""
        return dict(self._positions)

    def persist(self) -> None:
        """Public interface for saving state to disk.

        Called by the price feed after updating MFE/MAE and ratchet state.
        """
        self._save_state()

    def _save_state(self) -> None:
        """Atomic write: serialize to .tmp then os.replace."""
        data = {pid: bracket.to_dict() for pid, bracket in self._positions.items()}

        tmp_path = self.state_file.with_suffix(".tmp")
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, self.state_file)
        except OSError:
            logger.exception("Failed to save state to %s", self.state_file)

    def _load_state(self) -> None:
        """Load state from disk on startup. Tolerates missing/corrupt files."""
        if not self.state_file.exists():
            logger.debug("No state file found at %s, starting fresh", self.state_file)
            return

        try:
            with open(self.state_file) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Corrupt state file %s, starting fresh: %s", self.state_file, e)
            return

        if not isinstance(data, dict):
            logger.warning("State file has unexpected format, starting fresh")
            return

        for pid, bracket_data in data.items():
            try:
                self._positions[pid] = RatchetBracket.from_dict(bracket_data)
            except Exception:
                logger.exception("Failed to restore bracket for %s, skipping", pid)

        logger.info("Loaded %d positions from state file", len(self._positions))
