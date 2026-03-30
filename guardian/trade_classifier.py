"""
Trade classification by asset type and option premium price bucket.

Classifies trades into categories that exhibit similar MFE/MAE distributions,
enabling per-category exit parameter optimization. See project spec Section 5.
"""

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger("guardian.classifier")

# Symbols treated as index ETFs/indices for classification purposes
INDEX_SYMBOLS = frozenset({"SPY", "QQQ", "IWM", "DIA", "SPX", "NDX", "RUT"})

# Underlying price thresholds for equity classification
EQUITY_HIGH_PRICE_THRESHOLD = 400
EQUITY_MID_PRICE_THRESHOLD = 100

# Option premium price bucket thresholds (per contract, not per share)
PREMIUM_CHEAP_THRESHOLD = 2.00
PREMIUM_EXPENSIVE_THRESHOLD = 8.00


# OCC option symbol format: ROOT(1-6) + DATE(YYMMDD) + C/P + STRIKE*1000(8 digits)
_OCC_PATTERN = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def parse_occ_symbol(symbol: str) -> dict | None:
    """Parse an OCC-format option symbol into components.

    Example: 'SPY260220C00600000' -> {'underlying': 'SPY', 'option_type': 'call', 'strike': 600.0}
    Returns None for non-OCC symbols.
    """
    m = _OCC_PATTERN.match(symbol.strip().upper())
    if not m:
        return None
    return {
        "underlying": m.group(1),
        "option_type": "call" if m.group(3) == "C" else "put",
        "strike": int(m.group(4)) / 1000,
    }


@dataclass(frozen=True)
class TradeCategory:
    """Immutable trade classification result."""

    asset_type: str  # e.g. "index_etf_call", "equity_high_price_put", "equity_shares"
    price_bucket: str  # "cheap", "moderate", "expensive", "n/a"

    @property
    def key(self) -> str:
        """Profile lookup key: 'asset_type' or 'asset_type_price_bucket'."""
        if self.price_bucket == "n/a":
            return self.asset_type
        return f"{self.asset_type}_{self.price_bucket}"

    def __str__(self) -> str:
        return self.key


def classify_option_type(symbol: str) -> str | None:
    """Extract 'call' or 'put' from an option symbol.

    Tries OCC format first (e.g. 'SPY260220C00600000'), then falls back
    to human-readable TradesViz format ('SPY Feb 24, 2026 600.00 CALL').
    """
    occ = parse_occ_symbol(symbol)
    if occ:
        return occ["option_type"]
    upper = symbol.upper()
    if upper.endswith("CALL") or " CALL" in upper:
        return "call"
    if upper.endswith("PUT") or " PUT" in upper:
        return "put"
    return None


def parse_underlying(symbol: str) -> str:
    """Extract the underlying ticker from a symbol string.

    Tries OCC format first (e.g. 'SPY260220C00600000'), then falls back
    to splitting on whitespace ('SPY Feb 24, 2026 600.00 CALL' -> 'SPY').
    """
    occ = parse_occ_symbol(symbol)
    if occ:
        return occ["underlying"]
    return symbol.split()[0].upper()


def classify_price_bucket(option_premium: float) -> str:
    """Classify option premium into a price bucket."""
    if option_premium < PREMIUM_CHEAP_THRESHOLD:
        return "cheap"
    if option_premium < PREMIUM_EXPENSIVE_THRESHOLD:
        return "moderate"
    return "expensive"


def classify_trade(
    symbol: str,
    entry_price: float,
    asset_type_hint: str | None = None,
) -> TradeCategory:
    """
    Classify a trade into an asset type and price bucket.

    Args:
        symbol: Trade symbol (e.g. 'SPY Feb 24, 2026 600.00 CALL' or 'AAPL').
        entry_price: Entry price (option premium per share, or stock price).
        asset_type_hint: Optional hint from data source ('stock_option',
            'index_option', 'stock'). Used when symbol alone is ambiguous.

    Returns:
        TradeCategory with asset_type and price_bucket.
    """
    underlying = parse_underlying(symbol)
    option_type = classify_option_type(symbol)
    is_option = option_type is not None

    # Use hint to override detection if symbol parsing is ambiguous
    if not is_option and asset_type_hint in ("stock_option", "index_option"):
        is_option = True

    if is_option:
        is_index = underlying in INDEX_SYMBOLS
        if asset_type_hint == "index_option":
            is_index = True

        # option_type may be None if symbol lacks CALL/PUT (truncated export)
        type_suffix = f"_{option_type}" if option_type else ""

        if is_index:
            asset_type = f"index_etf{type_suffix}"
        else:
            asset_type = f"equity{type_suffix}"

        price_bucket = classify_price_bucket(entry_price)
        return TradeCategory(asset_type=asset_type, price_bucket=price_bucket)

    # Stock / equity shares
    return TradeCategory(asset_type="equity_shares", price_bucket="n/a")
