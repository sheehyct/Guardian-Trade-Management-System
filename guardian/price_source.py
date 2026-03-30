"""
Price source protocol and shared data types for price monitoring.

Defines the interface that price backends (REST polling, WebSocket streaming)
must implement, plus the PriceUpdate dataclass used for callbacks.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Protocol, runtime_checkable


@dataclass
class PriceUpdate:
    """A single price observation for one symbol."""

    symbol: str
    price: float
    bid: float | None = None
    ask: float | None = None
    timestamp: datetime = field(default_factory=datetime.now)


# Callback type: receives a dict of symbol -> PriceUpdate
PriceCallback = Callable[[dict[str, PriceUpdate]], None]


@runtime_checkable
class PriceSource(Protocol):
    """Protocol for price data backends.

    Implementations provide real-time price data via a callback mechanism.
    The orchestrator (PriceMonitor) registers a callback and manages
    subscriptions as positions open/close.
    """

    def set_callback(self, callback: PriceCallback) -> None:
        """Register the function to call when new prices arrive."""
        ...

    def subscribe(self, symbols: set[str]) -> None:
        """Add symbols to the watch list."""
        ...

    def unsubscribe(self, symbols: set[str]) -> None:
        """Remove symbols from the watch list."""
        ...

    async def start(self) -> None:
        """Start the price source (connect, begin polling, etc.)."""
        ...

    async def stop(self) -> None:
        """Stop the price source and release resources."""
        ...
