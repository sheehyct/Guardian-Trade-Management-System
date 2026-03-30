"""Tests for Coinbase PositionDetector -- adoption, offline close, order health, discovery."""

import pytest
from unittest.mock import AsyncMock, MagicMock

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.models import CompletedFuturesTrade, RatchetBracket
from guardian.coinbase.position_detector import PositionDetector
from guardian.coinbase.position_tracker import CoinbasePositionTracker


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_client():
    client = MagicMock()
    client.list_positions = AsyncMock(return_value=[])
    client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )
    client.list_open_orders = AsyncMock(return_value=[])
    client.create_limit_order = AsyncMock(return_value="tp-order-001")
    client.create_stop_limit_order = AsyncMock(return_value="sl-order-001")
    client.get_order = AsyncMock(return_value={"status": "OPEN"})
    return client


@pytest.fixture
def tracker(tmp_path):
    return CoinbasePositionTracker(state_file=tmp_path / "test_state.json")


@pytest.fixture
def detector(mock_client, tracker, coinbase_config):
    return PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
        dry_run=False,
    )


BROKER_LONG_POSITION = {
    "product_id": "CL-28MAR26-CDE",
    "side": "LONG",
    "avg_entry_price": "68.00",
    "number_of_contracts": "1",
}


# ---------------------------------------------------------------------------
# Position detection / adoption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detect_new_position_adopted(detector, mock_client, tracker):
    """Broker has a position not in the tracker -- should adopt it with TP/SL."""
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 1
    bracket = new_brackets[0]
    assert bracket.product_id == "CL-28MAR26-CDE"
    assert bracket.side == "LONG"
    assert bracket.entry_price == 68.00
    assert bracket.quantity == 1
    # TP = 68.00 + 150 * 0.01 = 69.50
    assert bracket.tp_price == 69.50
    # SL = 68.00 - 80 * 0.01 = 67.20
    assert bracket.sl_price == 67.20
    assert bracket.tp_order_id == "tp-order-001"
    assert bracket.sl_order_id == "sl-order-001"
    assert bracket.status == "monitoring"
    # Should be persisted in the tracker
    assert tracker.get_position("CL-28MAR26-CDE") is not None
    # TP and SL orders should have been placed
    mock_client.create_limit_order.assert_awaited_once()
    mock_client.create_stop_limit_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_detect_existing_position_resumed(detector, mock_client, tracker, sample_bracket):
    """Broker has a position already tracked -- should skip, no new orders."""
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[BROKER_LONG_POSITION])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 0
    mock_client.create_limit_order.assert_not_awaited()
    mock_client.create_stop_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_detect_position_no_instrument_config(detector, mock_client):
    """Product with no matching instrument config -- should be skipped."""
    unknown_position = {
        "product_id": "ZZ-UNKNOWN-FUT",
        "side": "LONG",
        "avg_entry_price": "100.00",
        "number_of_contracts": "1",
    }
    mock_client.list_positions = AsyncMock(return_value=[unknown_position])

    new_brackets = await detector.detect_positions()

    assert len(new_brackets) == 0
    mock_client.create_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_detect_api_failure_returns_empty(detector, mock_client):
    """list_positions raises CoinbaseAPIError -- should return empty list."""
    mock_client.list_positions = AsyncMock(
        side_effect=CoinbaseAPIError(500, "Internal Server Error")
    )

    new_brackets = await detector.detect_positions()

    assert new_brackets == []


# ---------------------------------------------------------------------------
# Offline close detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_offline_close_detected(detector, mock_client, tracker, sample_bracket):
    """Tracked position not on broker -- should be removed from tracker."""
    tracker.add_position(sample_bracket)
    # Broker returns no positions
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    assert tracker.get_position("CL-28MAR26-CDE") is None


@pytest.mark.asyncio
async def test_offline_close_completed_trade_created(
    detector, mock_client, tracker, sample_bracket
):
    """Offline close should journal a CompletedFuturesTrade with correct fields."""
    tracker.add_position(sample_bracket)
    mock_client.list_positions = AsyncMock(return_value=[])

    await detector.detect_positions()

    trades = detector.completed_trades
    assert len(trades) == 1
    trade = trades[0]
    assert isinstance(trade, CompletedFuturesTrade)
    assert trade.product_id == "CL-28MAR26-CDE"
    assert trade.side == "LONG"
    assert trade.entry_price == 68.00
    assert trade.quantity == 1
    assert trade.close_reason == "closed_while_offline"
    assert trade.instrument_name == "Micro Crude Oil"
    assert trade.ratchet_count == 0
    assert trade.exit_time is not None
    assert trade.entry_time is not None
    assert trade.max_favorable_price == 68.00
    assert trade.max_adverse_price == 68.00
    assert trade.final_tp_price == 69.50
    assert trade.final_sl_price == 67.20


# ---------------------------------------------------------------------------
# Order health check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_check_sl_missing_recreated(detector, mock_client, tracker, sample_bracket):
    """SL order no longer open -- new SL should be placed."""
    sample_bracket.tp_order_id = "tp-existing-001"
    sample_bracket.sl_order_id = "sl-missing-001"
    tracker.add_position(sample_bracket)

    # get_position returns the position (still on broker)
    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )
    # get_order: TP is OPEN, SL is CANCELLED
    async def mock_get_order(order_id):
        if order_id == "tp-existing-001":
            return {"status": "OPEN"}
        elif order_id == "sl-missing-001":
            return {"status": "CANCELLED"}
        return None

    mock_client.get_order = AsyncMock(side_effect=mock_get_order)

    await detector.check_order_health()

    # SL should have been recreated
    mock_client.create_stop_limit_order.assert_awaited_once()
    # TP should NOT have been recreated
    mock_client.create_limit_order.assert_not_awaited()
    # The bracket should have the new SL order id
    bracket = tracker.get_position("CL-28MAR26-CDE")
    assert bracket.sl_order_id == "sl-order-001"


@pytest.mark.asyncio
async def test_health_check_tp_missing_recreated(detector, mock_client, tracker, sample_bracket):
    """TP order no longer open -- new TP should be placed."""
    sample_bracket.tp_order_id = "tp-missing-001"
    sample_bracket.sl_order_id = "sl-existing-001"
    tracker.add_position(sample_bracket)

    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )

    async def mock_get_order(order_id):
        if order_id == "sl-existing-001":
            return {"status": "OPEN"}
        elif order_id == "tp-missing-001":
            return {"status": "FILLED"}
        return None

    mock_client.get_order = AsyncMock(side_effect=mock_get_order)

    await detector.check_order_health()

    mock_client.create_limit_order.assert_awaited_once()
    mock_client.create_stop_limit_order.assert_not_awaited()
    bracket = tracker.get_position("CL-28MAR26-CDE")
    assert bracket.tp_order_id == "tp-order-001"


@pytest.mark.asyncio
async def test_health_check_position_gone_closed(detector, mock_client, tracker, sample_bracket):
    """Position no longer on broker -- bracket should be closed and removed."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "sl-001"
    tracker.add_position(sample_bracket)

    # get_position returns None (position gone)
    mock_client.get_position = AsyncMock(return_value=None)
    # cancel_order needed for cleanup of remaining TP/SL
    mock_client.cancel_order = AsyncMock(return_value=True)

    await detector.check_order_health()

    # Remaining TP and SL orders should have been cancelled
    assert mock_client.cancel_order.await_count == 2
    mock_client.cancel_order.assert_any_await("tp-001")
    mock_client.cancel_order.assert_any_await("sl-001")
    # Position should have been removed from tracker
    assert tracker.get_position("CL-28MAR26-CDE") is None
    # A completed trade should have been journaled
    trades = detector.completed_trades
    assert len(trades) == 1
    assert trades[0].close_reason == "closed_while_offline"


@pytest.mark.asyncio
async def test_health_check_skips_sl_in_flight(mock_client, tracker, coinbase_config, sample_bracket):
    """Health check should skip brackets whose product_id is in the
    sl_in_flight set (cancel-replace in progress from RatchetManager)."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "sl-being-replaced"
    tracker.add_position(sample_bracket)

    # Simulate in-flight SL operation
    sl_in_flight = {sample_bracket.product_id}
    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
        sl_in_flight=sl_in_flight,
    )

    await detector.check_order_health()

    # Health check should NOT have queried position or orders
    mock_client.get_position.assert_not_awaited()
    mock_client.get_order.assert_not_awaited()
    # No orders recreated
    mock_client.create_stop_limit_order.assert_not_awaited()
    mock_client.create_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_health_check_proceeds_when_not_in_flight(mock_client, tracker, coinbase_config, sample_bracket):
    """Health check proceeds normally when product_id is NOT in sl_in_flight."""
    sample_bracket.tp_order_id = "tp-001"
    sample_bracket.sl_order_id = "sl-001"
    tracker.add_position(sample_bracket)

    # Empty in-flight set -- should proceed normally
    sl_in_flight: set[str] = set()
    detector = PositionDetector(
        client=mock_client,
        tracker=tracker,
        config=coinbase_config,
        sl_in_flight=sl_in_flight,
    )

    mock_client.get_position = AsyncMock(
        return_value={"product_id": "CL-28MAR26-CDE", "side": "LONG"}
    )

    await detector.check_order_health()

    # Health check DID query position and orders
    mock_client.get_position.assert_awaited_once()
    mock_client.get_order.assert_awaited()


# ---------------------------------------------------------------------------
# Order discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_orders_finds_tp_and_sl(detector, mock_client, cl_instrument):
    """Existing limit + stop-limit orders should be matched as TP and SL."""
    tp_order = {
        "order_id": "tp-existing-001",
        "side": "SELL",
        "order_configuration": {
            "limit_limit_gtc": {"limit_price": "69.50", "base_size": "1"}
        },
    }
    sl_order = {
        "order_id": "sl-existing-001",
        "side": "SELL",
        "order_configuration": {
            "stop_limit_stop_limit_gtc": {"stop_price": "67.20", "limit_price": "67.20"}
        },
    }
    mock_client.list_open_orders = AsyncMock(return_value=[tp_order, sl_order])

    tp_match, sl_match = await detector._discover_orders(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        entry_price=68.00,
    )

    assert tp_match is not None
    assert tp_match["order_id"] == "tp-existing-001"
    assert tp_match["price"] == 69.50
    assert sl_match is not None
    assert sl_match["order_id"] == "sl-existing-001"
    assert sl_match["price"] == 67.20


@pytest.mark.asyncio
async def test_discover_orders_empty(detector, mock_client, cl_instrument):
    """No matching orders found -- both should be None."""
    mock_client.list_open_orders = AsyncMock(return_value=[])

    tp_match, sl_match = await detector._discover_orders(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        entry_price=68.00,
    )

    assert tp_match is None
    assert sl_match is None


# ---------------------------------------------------------------------------
# Instrument resolution
# ---------------------------------------------------------------------------


def test_resolve_instrument_prefix_match(detector):
    """'CL-28MAR26-CDE' should resolve to the 'CL' instrument config."""
    instrument = detector._resolve_instrument("CL-28MAR26-CDE")

    assert instrument is not None
    assert instrument.display_name == "Micro Crude Oil"
    assert instrument.tick_size == 0.01
    assert instrument.tick_value == 1.00
    assert instrument.default_tp_ticks == 150
    assert instrument.default_sl_ticks == 80


# ---------------------------------------------------------------------------
# Side extraction
# ---------------------------------------------------------------------------


class TestExtractSide:
    """Tests for _extract_side with various Coinbase response formats."""

    def test_plain_long(self):
        assert PositionDetector._extract_side({"side": "LONG"}) == "LONG"

    def test_plain_short(self):
        assert PositionDetector._extract_side({"side": "SHORT"}) == "SHORT"

    def test_lowercase(self):
        assert PositionDetector._extract_side({"side": "long"}) == "LONG"
        assert PositionDetector._extract_side({"side": "short"}) == "SHORT"

    def test_sdk_enum_long(self):
        assert PositionDetector._extract_side(
            {"side": "FUTURES_POSITION_SIDE_LONG"}
        ) == "LONG"

    def test_sdk_enum_short(self):
        assert PositionDetector._extract_side(
            {"side": "FUTURES_POSITION_SIDE_SHORT"}
        ) == "SHORT"

    def test_negative_qty_is_short(self):
        assert PositionDetector._extract_side(
            {"side": "", "number_of_contracts": "-2"}
        ) == "SHORT"

    def test_no_side_field_returns_none(self):
        assert PositionDetector._extract_side({}) is None
