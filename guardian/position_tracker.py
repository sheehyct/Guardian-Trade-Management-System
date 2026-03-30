"""
Tracks all active positions and their associated exit brackets.
Provides state management for the GUARDIAN system.

Key responsibilities:
- Maintain registry of active positions with exit brackets
- Detect orphaned positions (positions without exit orders)
- Persist state for crash recovery via atomic file writes
"""

import json
import logging
import os
import re
from datetime import date, datetime
from pathlib import Path

from guardian.exit_manager import ExitBracket

logger = logging.getLogger("guardian.positions")

_OCC_DATE_RE = re.compile(r"^[A-Z]{1,6}(\d{6})[CP]\d{8}$")


def parse_occ_expiration(symbol: str) -> date | None:
    """Extract expiration date from an OCC option symbol.

    Returns None if the symbol is not valid OCC format.
    """
    m = _OCC_DATE_RE.match(symbol.strip().upper())
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%y%m%d").date()
    except ValueError:
        return None


class PositionTracker:
    """Tracks positions and their GUARDIAN exit brackets."""

    def __init__(self, state_file: Path):
        self.state_file = state_file
        self._positions: dict[str, ExitBracket] = {}
        self._load_state()

    def add_position(self, bracket: ExitBracket):
        """Register a new managed position."""
        self._positions[bracket.position_symbol] = bracket
        self._save_state()
        logger.info("Tracking position: %s", bracket.position_symbol)

    def remove_position(self, symbol: str):
        """Remove a completed position."""
        if symbol in self._positions:
            del self._positions[symbol]
            self._save_state()
            logger.info("Removed position: %s", symbol)

    def get_position(self, symbol: str) -> ExitBracket | None:
        """Lookup a tracked position by symbol."""
        return self._positions.get(symbol)

    def get_active_positions(self) -> list[ExitBracket]:
        """Return all positions with active or trailing exit brackets."""
        return [b for b in self._positions.values() if b.status in ("active", "trailing")]

    def get_unmanaged_positions(self, broker_positions: list[dict]) -> list[dict]:
        """
        Compare broker positions against tracked positions.
        Returns positions that exist at broker but have no exit bracket.
        """
        managed_symbols = set(self._positions.keys())
        return [p for p in broker_positions if p["symbol"] not in managed_symbols]

    def remove_expired_positions(self, today: date | None = None) -> list[str]:
        """Remove positions whose option contracts have expired.

        Parses the expiration date from each OCC symbol and removes
        any position whose expiration is strictly before *today*.

        Returns list of removed symbol names.
        """
        today = today or date.today()
        removed: list[str] = []
        for symbol in list(self._positions):
            exp = parse_occ_expiration(symbol)
            if exp is not None and exp < today:
                removed.append(symbol)
                del self._positions[symbol]
                logger.warning(
                    "Removed expired position: %s (expired %s)", symbol, exp
                )
        if removed:
            self._save_state()
        return removed

    def persist(self):
        """Public interface to persist current state to disk.

        Called by PriceMonitor after updating MFE/MAE fields.
        """
        self._save_state()

    def _save_state(self):
        """Persist state atomically: write to .tmp then rename."""
        data = {}
        for symbol, bracket in self._positions.items():
            data[symbol] = {
                "position_symbol": bracket.position_symbol,
                "entry_price": bracket.entry_price,
                "entry_quantity": bracket.entry_quantity,
                "profit_target_price": bracket.profit_target_price,
                "stop_loss_price": bracket.stop_loss_price,
                "profit_order_id": bracket.profit_order_id,
                "stop_order_id": bracket.stop_order_id,
                "oco_order_id": bracket.oco_order_id,
                "profile_key": bracket.profile_key,
                "vix_regime": bracket.vix_regime,
                "vix_at_entry": bracket.vix_at_entry,
                "status": bracket.status,
                "created_at": bracket.created_at.isoformat(),
                "mfe_price": bracket.mfe_price,
                "mae_price": bracket.mae_price,
                "mfe_pct": bracket.mfe_pct,
                "mae_pct": bracket.mae_pct,
                "current_price": bracket.current_price,
                "last_price_update": (
                    bracket.last_price_update.isoformat()
                    if bracket.last_price_update else None
                ),
                "trailing_stop_active": bracket.trailing_stop_active,
                "trailing_stop_price": bracket.trailing_stop_price,
                "trailing_activation_pct": bracket.trailing_activation_pct,
                "trailing_distance_pct": bracket.trailing_distance_pct,
                "trailing_activated_at": (
                    bracket.trailing_activated_at.isoformat()
                    if bracket.trailing_activated_at else None
                ),
                "trailing_stop_order_id": bracket.trailing_stop_order_id,
            }

        tmp_path = self.state_file.with_suffix(".tmp")
        with open(tmp_path, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, self.state_file)

    def _load_state(self):
        """Load state from disk on startup."""
        if not self.state_file.exists():
            logger.info("No state file found, starting fresh")
            return

        try:
            with open(self.state_file) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Corrupt state file %s: %s — starting fresh", self.state_file, e)
            self._positions = {}
            return

        for symbol, entry in data.items():
            last_update_raw = entry.get("last_price_update")
            trailing_activated_raw = entry.get("trailing_activated_at")
            self._positions[symbol] = ExitBracket(
                position_symbol=entry["position_symbol"],
                entry_price=entry["entry_price"],
                entry_quantity=entry["entry_quantity"],
                profit_target_price=entry["profit_target_price"],
                stop_loss_price=entry["stop_loss_price"],
                profit_order_id=entry.get("profit_order_id"),
                stop_order_id=entry.get("stop_order_id"),
                oco_order_id=entry.get("oco_order_id"),
                profile_key=entry.get("profile_key"),
                vix_regime=entry.get("vix_regime"),
                vix_at_entry=entry.get("vix_at_entry"),
                status=entry.get("status", "pending"),
                created_at=datetime.fromisoformat(entry["created_at"]),
                mfe_price=entry.get("mfe_price"),
                mae_price=entry.get("mae_price"),
                mfe_pct=entry.get("mfe_pct"),
                mae_pct=entry.get("mae_pct"),
                current_price=entry.get("current_price"),
                last_price_update=(
                    datetime.fromisoformat(last_update_raw)
                    if last_update_raw else None
                ),
                trailing_stop_active=entry.get("trailing_stop_active", False),
                trailing_stop_price=entry.get("trailing_stop_price"),
                trailing_activation_pct=entry.get("trailing_activation_pct"),
                trailing_distance_pct=entry.get("trailing_distance_pct"),
                trailing_activated_at=(
                    datetime.fromisoformat(trailing_activated_raw)
                    if trailing_activated_raw else None
                ),
                trailing_stop_order_id=entry.get("trailing_stop_order_id"),
            )

        logger.info("Loaded %d positions from state file", len(self._positions))
