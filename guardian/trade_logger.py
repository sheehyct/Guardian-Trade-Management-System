"""
Trade journal and analytics logging.
Records every trade managed by GUARDIAN for later analysis.

Output format compatible with:
- TradesViz CSV import
- ATLAS Trade Analytics Engine (future integration)
- Standalone analysis notebooks

Key data captured per trade:
- Entry time, price, symbol, quantity
- Exit time, price, exit reason (target/stop/eod/manual)
- P&L (dollar and percentage)
- Hold duration
- Maximum Favorable Excursion (MFE) - if price streaming enabled
- Maximum Adverse Excursion (MAE) - if price streaming enabled
"""

import csv
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("guardian.journal")


@dataclass
class CompletedTrade:
    symbol: str
    entry_time: datetime
    entry_price: float
    exit_time: datetime
    exit_price: float
    quantity: int
    direction: str  # "CALL" or "PUT" for options
    exit_reason: str  # "profit_target", "stop_loss", "eod_flatten", "manual"
    pnl_dollars: float
    pnl_percent: float
    hold_duration_seconds: int
    profit_target_price: float
    stop_loss_price: float
    # V2 additions (PriceMonitor):
    mfe_price: float | None = None  # Best price during hold
    mae_price: float | None = None  # Worst price during hold
    mfe_pct: float | None = None
    mae_pct: float | None = None
    # V3 additions (validation tracking / scorecard):
    profile_key: str | None = None  # Exit profile category used
    vix_regime: str | None = None  # VIX regime at entry
    vix_at_entry: float | None = None  # VIX level at entry
    # V4 additions (trailing stops):
    trailing_stop_active: bool = False
    trailing_stop_price: float | None = None


def build_completed_trade(bracket, exit_event: dict) -> CompletedTrade:
    """Build a CompletedTrade from an ExitBracket and exit fill event.

    Args:
        bracket: The ExitBracket that was managing this position.
        exit_event: The Tradier fill event for the exit order.

    Returns:
        A fully populated CompletedTrade ready for journaling.
    """
    raw_exit_price = exit_event.get("avg_fill_price")
    if raw_exit_price is None:
        logger.error(
            "Exit event missing avg_fill_price for %s -- P&L will be inaccurate: %s",
            bracket.position_symbol,
            exit_event,
        )
    exit_price = float(raw_exit_price) if raw_exit_price is not None else 0.0
    exit_time = datetime.now()

    raw_date = exit_event.get("transaction_date") or exit_event.get("create_date")
    if raw_date:
        try:
            parsed = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            # Strip timezone to match bracket.created_at (naive datetime)
            exit_time = parsed.replace(tzinfo=None)
        except (ValueError, AttributeError, TypeError):
            logger.warning(
                "Could not parse exit timestamp '%s' for %s -- "
                "using current time; hold_duration will be approximate",
                raw_date,
                bracket.position_symbol,
            )

    entry_price = bracket.entry_price
    pnl_dollars = round((exit_price - entry_price) * bracket.entry_quantity * 100, 2)
    pnl_percent = round((exit_price - entry_price) / entry_price, 4) if entry_price else 0.0

    hold_seconds = int((exit_time - bracket.created_at).total_seconds())
    if hold_seconds < 0:
        hold_seconds = 0

    # Determine exit reason from which order filled
    exit_order_id = exit_event.get("id")
    if exit_order_id == bracket.trailing_stop_order_id:
        exit_reason = "trailing_stop"
    elif exit_order_id == bracket.profit_order_id:
        exit_reason = "profit_target"
    elif exit_order_id == bracket.stop_order_id:
        exit_reason = "stop_loss"
    else:
        exit_reason = "unknown"

    # Determine direction from option symbol (OCC format only)
    symbol = bracket.position_symbol
    direction = "UNKNOWN"
    if len(symbol) >= 16:
        # OCC format: last 15 chars, char at index -9 is C or P
        cp_char = symbol[-9]
        if cp_char == "C":
            direction = "CALL"
        elif cp_char == "P":
            direction = "PUT"

    return CompletedTrade(
        symbol=symbol,
        entry_time=bracket.created_at,
        entry_price=entry_price,
        exit_time=exit_time,
        exit_price=exit_price,
        quantity=bracket.entry_quantity,
        direction=direction,
        exit_reason=exit_reason,
        pnl_dollars=pnl_dollars,
        pnl_percent=pnl_percent,
        hold_duration_seconds=hold_seconds,
        profit_target_price=bracket.profit_target_price,
        stop_loss_price=bracket.stop_loss_price,
        mfe_price=bracket.mfe_price,
        mae_price=bracket.mae_price,
        mfe_pct=bracket.mfe_pct,
        mae_pct=bracket.mae_pct,
        profile_key=bracket.profile_key,
        vix_regime=bracket.vix_regime,
        vix_at_entry=bracket.vix_at_entry,
        trailing_stop_active=bracket.trailing_stop_active,
        trailing_stop_price=bracket.trailing_stop_price,
    )


# TradesViz CSV columns
_TRADESVIZ_COLUMNS = [
    "Date/Time",
    "Symbol",
    "Action",
    "Quantity",
    "Price",
    "PnL",
    "Notes",
]


class TradeLogger:
    """Records and exports trade history."""

    def __init__(self, journal_path: Path):
        self.journal_path = journal_path
        self._trades: list[CompletedTrade] = []
        self._load()

    def record_trade(self, trade: CompletedTrade):
        """Add completed trade to journal."""
        self._trades.append(trade)
        self._save()
        logger.info(
            "TRADE COMPLETE: %s %s $%+.2f (%+.1f%%) via %s held %ds",
            trade.symbol,
            "WIN" if trade.pnl_dollars > 0 else "LOSS",
            trade.pnl_dollars,
            trade.pnl_percent * 100,
            trade.exit_reason,
            trade.hold_duration_seconds,
        )

    def get_trades(self) -> list[CompletedTrade]:
        """Return all recorded trades."""
        return list(self._trades)

    def get_summary_stats(self) -> dict:
        """Calculate running statistics."""
        if not self._trades:
            return {}

        wins = [t for t in self._trades if t.pnl_dollars > 0]
        losses = [t for t in self._trades if t.pnl_dollars <= 0]

        return {
            "total_trades": len(self._trades),
            "win_rate": len(wins) / len(self._trades),
            "total_pnl": sum(t.pnl_dollars for t in self._trades),
            "avg_win": sum(t.pnl_dollars for t in wins) / len(wins) if wins else 0,
            "avg_loss": sum(t.pnl_dollars for t in losses) / len(losses) if losses else 0,
            "largest_win": max((t.pnl_dollars for t in wins), default=0),
            "largest_loss": min((t.pnl_dollars for t in losses), default=0),
            "avg_hold_seconds": sum(t.hold_duration_seconds for t in self._trades)
            / len(self._trades),
            "exits_by_reason": {
                reason: len([t for t in self._trades if t.exit_reason == reason])
                for reason in set(t.exit_reason for t in self._trades)
            },
        }

    def export_tradesviz_csv(self, output_path: Path):
        """Export in TradesViz-compatible CSV format.

        TradesViz expects paired entry/exit rows per trade.
        """
        with open(output_path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(_TRADESVIZ_COLUMNS)

            for trade in self._trades:
                # Entry row
                writer.writerow(
                    [
                        trade.entry_time.strftime("%Y-%m-%d %H:%M:%S"),
                        trade.symbol,
                        "BUY",
                        trade.quantity,
                        f"{trade.entry_price:.2f}",
                        "",
                        f"direction={trade.direction}",
                    ]
                )
                # Exit row
                writer.writerow(
                    [
                        trade.exit_time.strftime("%Y-%m-%d %H:%M:%S"),
                        trade.symbol,
                        "SELL",
                        trade.quantity,
                        f"{trade.exit_price:.2f}",
                        f"{trade.pnl_dollars:.2f}",
                        f"exit={trade.exit_reason}",
                    ]
                )

    def _save(self):
        """Persist to JSONL with atomic write (one JSON object per line)."""
        tmp_path = self.journal_path.with_suffix(".tmp")
        with open(tmp_path, "w") as f:
            for trade in self._trades:
                d = asdict(trade)
                d["entry_time"] = trade.entry_time.isoformat()
                d["exit_time"] = trade.exit_time.isoformat()
                f.write(json.dumps(d) + "\n")
        os.replace(tmp_path, self.journal_path)

    def _load(self):
        """Load from JSONL (one JSON object per line)."""
        if not self.journal_path.exists():
            logger.info("No trade journal found, starting fresh")
            return

        try:
            with open(self.journal_path) as f:
                lines = f.readlines()
        except OSError as e:
            logger.warning("Cannot read journal file %s: %s - starting fresh", self.journal_path, e)
            self._trades = []
            return

        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                record["entry_time"] = datetime.fromisoformat(record["entry_time"])
                record["exit_time"] = datetime.fromisoformat(record["exit_time"])
                self._trades.append(CompletedTrade(**record))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
                logger.warning("Skipping corrupt journal entry %d: %s", i, e)

        logger.info("Loaded %d trades from journal", len(self._trades))
