"""
Import historical trades from TradesViz CSV exports.

Merges two data sources:
  1. Bulk trades export (trades_export_*.csv): entry/exit prices, quantities, PnL
  2. Dashboard export (export *.csv): Price MFE/MAE, Max/Min Running PnL

The bulk export has per-trade financial data but no MFE/MAE.
The dashboard export has MFE/MAE but no entry/exit prices.
Merging on symbol + open timestamp gives the complete picture.
"""

import csv
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from guardian.trade_classifier import TradeCategory, classify_trade

logger = logging.getLogger("guardian.tradesviz")


@dataclass
class ImportedTrade:
    """A historical trade imported from TradesViz with MFE/MAE data."""

    # Identity
    symbol: str
    underlying: str
    asset_type: str  # 'stock_option', 'index_option', 'stock'
    category: TradeCategory

    # Entry / Exit
    open_date: datetime
    close_date: datetime
    position: str  # 'long' or 'short'
    direction: str  # 'CALL', 'PUT', or 'LONG' for stocks
    entry_price: float  # per-share option premium or stock price
    exit_price: float
    quantity: float  # total contracts or shares (one side)

    # P&L
    pnl_dollars: float
    pnl_percent: float  # pnl / cost basis
    hold_duration_seconds: float

    # MFE/MAE -- underlying price extremes (from dashboard export)
    price_mfe: float | None = None  # underlying price at max favorable point
    price_mae: float | None = None  # underlying price at max adverse point

    # MFE/MAE -- dollar P&L extremes (from dashboard export)
    max_running_pnl: float | None = None  # best dollar P&L during hold
    min_running_pnl: float | None = None  # worst dollar P&L during hold

    # MFE/MAE -- computed percentages (relative to cost basis)
    mfe_pct: float | None = None  # max_running_pnl / cost_basis
    mae_pct: float | None = None  # min_running_pnl / cost_basis
    etd_pct: float | None = None  # (max_running_pnl - pnl) / cost_basis

    # Option metadata
    strike: float | None = None
    expiry: str | None = None

    # Merge tracking
    has_dashboard_data: bool = False


@dataclass
class ImportResult:
    """Summary of a TradesViz import operation."""

    total_bulk: int = 0
    total_dashboard: int = 0
    merged: int = 0
    bulk_only: int = 0
    dashboard_only: int = 0
    trades: list[ImportedTrade] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def with_mfe_mae(self) -> int:
        return sum(1 for t in self.trades if t.mfe_pct is not None)

    def summary(self) -> str:
        lines = [
            f"TradesViz Import: {len(self.trades)} trades loaded",
            f"  Bulk export: {self.total_bulk} trades",
            f"  Dashboard export: {self.total_dashboard} trades",
            f"  Merged (both sources): {self.merged}",
            f"  Bulk only (no MFE/MAE): {self.bulk_only}",
            f"  With MFE/MAE data: {self.with_mfe_mae}",
        ]
        if self.skipped:
            lines.append(f"  Skipped: {len(self.skipped)}")
        return "\n".join(lines)


def _parse_timestamp(ts: str) -> datetime:
    """Parse ISO timestamp from TradesViz exports."""
    ts = ts.strip()
    if ts.endswith("+0000") or ts.endswith("-0000"):
        ts = ts[:-5] + "+00:00"
    return datetime.fromisoformat(ts)


def _parse_float(val: str) -> float | None:
    """Parse a float value, returning None for empty/invalid."""
    val = val.strip()
    if not val or val.lower() in ("n/a", "na", "null", ""):
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _normalize_symbol(symbol: str) -> str:
    """Normalize symbol for matching between exports.

    Both exports use the same human-readable format:
    'SPY Feb 24, 2026 600.00 CALL' for options, 'AAPL' for stocks.
    Strip whitespace and normalize case.
    """
    return " ".join(symbol.strip().split())


def _option_direction(symbol: str) -> str:
    """Extract direction from symbol: CALL, PUT, or LONG for stocks."""
    upper = symbol.upper()
    if "CALL" in upper:
        return "CALL"
    if "PUT" in upper:
        return "PUT"
    return "LONG"


def load_bulk_export(path: Path) -> dict[str, dict]:
    """Load the bulk trades export CSV.

    Returns a dict keyed by (normalized_symbol, open_date_str) for merging.
    """
    trades = {}
    with open(path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            symbol = _normalize_symbol(row["symbol"])
            open_date = row["open_date"].strip()
            key = (symbol, open_date[:19])  # trim to second precision
            trades[key] = row
    return trades


def load_dashboard_export(path: Path) -> dict[str, dict]:
    """Load the dashboard export CSV (has MFE/MAE data).

    Returns a dict keyed by (normalized_symbol, open_date_str) for merging.
    """
    trades = {}
    with open(path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            symbol = _normalize_symbol(row["Symbol"])
            open_date = row["Open Timestamp"].strip()
            key = (symbol, open_date[:19])
            trades[key] = row
    return trades


def import_trades(
    bulk_path: Path,
    dashboard_path: Path | None = None,
) -> ImportResult:
    """
    Import trades from TradesViz exports.

    Args:
        bulk_path: Path to bulk trades_export CSV (required).
        dashboard_path: Path to dashboard export CSV with MFE/MAE (optional).

    Returns:
        ImportResult with all loaded trades and merge statistics.
    """
    result = ImportResult()

    # Load bulk export
    bulk_data = load_bulk_export(bulk_path)
    result.total_bulk = len(bulk_data)
    logger.info("Loaded %d trades from bulk export", len(bulk_data))

    # Load dashboard export if provided
    dashboard_data: dict[str, dict] = {}
    if dashboard_path is not None:
        dashboard_data = load_dashboard_export(dashboard_path)
        result.total_dashboard = len(dashboard_data)
        logger.info("Loaded %d trades from dashboard export", len(dashboard_data))

    # Build trades from bulk export, enriching with dashboard data
    for key, bulk_row in bulk_data.items():
        try:
            trade = _build_trade(bulk_row, dashboard_data.get(key))
            if trade is not None:
                result.trades.append(trade)
                if trade.has_dashboard_data:
                    result.merged += 1
                else:
                    result.bulk_only += 1
        except Exception as e:
            sym = bulk_row.get("symbol", "?")
            result.skipped.append(f"{sym}: {e}")
            logger.warning("Skipped trade %s: %s", sym, e)

    # Count dashboard-only trades (not in bulk export)
    bulk_keys = set(bulk_data.keys())
    for dkey in dashboard_data:
        if dkey not in bulk_keys:
            result.dashboard_only += 1

    logger.info(result.summary())
    return result


def _build_trade(
    bulk: dict,
    dashboard: dict | None,
) -> ImportedTrade | None:
    """Build an ImportedTrade from bulk export row, optionally enriched
    with dashboard MFE/MAE data."""

    symbol = _normalize_symbol(bulk["symbol"])
    underlying = bulk.get("underlying", "").strip() or symbol.split()[0]
    asset_type = bulk.get("asset_type", "").strip()
    position = bulk.get("trade_position", "long").strip()

    # Parse prices and quantities
    entry_price = _parse_float(bulk["open_price"])
    exit_price = _parse_float(bulk["close_price"])
    quantity_buy = _parse_float(bulk["total_buy_quantity"])

    if entry_price is None or quantity_buy is None or quantity_buy == 0:
        return None

    if exit_price is None:
        exit_price = 0.0

    # Use buy-side quantity as the position size
    quantity = quantity_buy

    # Compute cost basis (total dollars invested)
    # For options, entry_price is per-share; multiply by 100 for per-contract
    is_option = asset_type in ("stock_option", "index_option")
    multiplier = 100 if is_option else 1
    cost_basis = abs(entry_price * quantity * multiplier)

    if cost_basis == 0:
        return None

    # P&L
    pnl_dollars = _parse_float(bulk["base_net_pnl"]) or 0.0
    pnl_percent = pnl_dollars / cost_basis if cost_basis else 0.0

    # Timestamps and duration
    open_date = _parse_timestamp(bulk["open_date"])
    close_date_str = bulk.get("close_date", "").strip()
    if close_date_str:
        try:
            close_date = _parse_timestamp(close_date_str)
        except ValueError:
            close_date = _parse_timestamp(bulk["last_execution_date"])
    else:
        close_date = _parse_timestamp(bulk["last_execution_date"])

    hold_secs = _parse_float(bulk.get("total_duration", "0")) or 0.0

    # Classification
    direction = _option_direction(symbol)
    category = classify_trade(symbol, entry_price, asset_type_hint=asset_type)

    trade = ImportedTrade(
        symbol=symbol,
        underlying=underlying,
        asset_type=asset_type,
        category=category,
        open_date=open_date,
        close_date=close_date,
        position=position,
        direction=direction,
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=quantity,
        pnl_dollars=pnl_dollars,
        pnl_percent=pnl_percent,
        hold_duration_seconds=hold_secs,
    )

    # Enrich with dashboard MFE/MAE data
    if dashboard is not None:
        trade.has_dashboard_data = True
        trade.price_mfe = _parse_float(dashboard.get("Price MFE", ""))
        trade.price_mae = _parse_float(dashboard.get("Price MAE", ""))
        trade.max_running_pnl = _parse_float(dashboard.get("Max Running PnL", ""))
        trade.min_running_pnl = _parse_float(dashboard.get("Min Running PnL", ""))

        # Parse option metadata from dashboard
        strike_str = dashboard.get("Strikes", "")
        if strike_str:
            trade.strike = _parse_float(strike_str)
        trade.expiry = dashboard.get("Expiries", "").strip() or None

        # Compute MFE/MAE percentages from dollar P&L vs cost basis
        if trade.max_running_pnl is not None and cost_basis > 0:
            trade.mfe_pct = trade.max_running_pnl / cost_basis
        if trade.min_running_pnl is not None and cost_basis > 0:
            trade.mae_pct = trade.min_running_pnl / cost_basis
        # ETD: how much profit was given back from peak
        if trade.max_running_pnl is not None and cost_basis > 0:
            trade.etd_pct = (trade.max_running_pnl - pnl_dollars) / cost_basis

    return trade
