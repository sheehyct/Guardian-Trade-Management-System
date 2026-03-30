"""
Coinbase FCM Futures ratchet exit manager.

Separate module from the Tradier GUARDIAN -- manages trailing stop-loss
ratcheting for Coinbase FCM futures (crude oil, gold, silver, crypto).
"""

from guardian.coinbase.event_loop import CoinbaseEventLoop
from guardian.coinbase.models import CompletedFuturesTrade, RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.price_feed import CoinbasePriceFeed
from guardian.coinbase.ratchet_manager import RatchetManager

__all__ = [
    "CoinbaseEventLoop",
    "CoinbasePriceFeed",
    "CompletedFuturesTrade",
    "PositionDetector",
    "RatchetBracket",
    "RatchetManager",
]
