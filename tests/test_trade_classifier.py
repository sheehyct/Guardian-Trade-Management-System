"""Tests for trade classification by asset type and price bucket."""

from guardian.trade_classifier import (
    INDEX_SYMBOLS,
    TradeCategory,
    classify_option_type,
    classify_price_bucket,
    classify_trade,
    parse_occ_symbol,
    parse_underlying,
)


class TestParseUnderlying:
    def test_option_symbol(self):
        assert parse_underlying("SPY Feb 24, 2026 600.00 CALL") == "SPY"

    def test_stock_symbol(self):
        assert parse_underlying("AAPL") == "AAPL"

    def test_lowercase_normalized(self):
        assert parse_underlying("spy Feb 24, 2026 600.00 CALL") == "SPY"

    def test_multi_word_takes_first(self):
        assert parse_underlying("LUNR Mar 07, 2025 11.00 CALL") == "LUNR"


class TestClassifyOptionType:
    def test_call(self):
        assert classify_option_type("SPY Feb 24, 2026 600.00 CALL") == "call"

    def test_put(self):
        assert classify_option_type("QQQ Dec 16, 2025 609.00 PUT") == "put"

    def test_stock_returns_none(self):
        assert classify_option_type("AAPL") is None

    def test_case_insensitive(self):
        assert classify_option_type("spy call") == "call"


class TestClassifyPriceBucket:
    def test_cheap(self):
        assert classify_price_bucket(0.50) == "cheap"
        assert classify_price_bucket(1.99) == "cheap"

    def test_moderate(self):
        assert classify_price_bucket(2.00) == "moderate"
        assert classify_price_bucket(7.99) == "moderate"

    def test_expensive(self):
        assert classify_price_bucket(8.00) == "expensive"
        assert classify_price_bucket(25.00) == "expensive"


class TestTradeCategory:
    def test_key_with_bucket(self):
        cat = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        assert cat.key == "index_etf_call_cheap"

    def test_key_without_bucket(self):
        cat = TradeCategory(asset_type="equity_shares", price_bucket="n/a")
        assert cat.key == "equity_shares"

    def test_hashable(self):
        cat1 = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        cat2 = TradeCategory(asset_type="index_etf_call", price_bucket="cheap")
        assert cat1 == cat2
        assert hash(cat1) == hash(cat2)
        # Can be used as dict key
        d = {cat1: "test"}
        assert d[cat2] == "test"

    def test_str(self):
        cat = TradeCategory(asset_type="equity_put", price_bucket="moderate")
        assert str(cat) == "equity_put_moderate"


class TestClassifyTrade:
    def test_spy_call_cheap(self):
        cat = classify_trade("SPY Feb 24, 2026 600.00 CALL", entry_price=1.50)
        assert cat.asset_type == "index_etf_call"
        assert cat.price_bucket == "cheap"

    def test_qqq_put_moderate(self):
        cat = classify_trade("QQQ Dec 16, 2025 609.00 PUT", entry_price=3.50)
        assert cat.asset_type == "index_etf_put"
        assert cat.price_bucket == "moderate"

    def test_spx_index_option(self):
        cat = classify_trade(
            "SPX Feb 24, 2026 6710.00 PUT",
            entry_price=5.00,
            asset_type_hint="index_option",
        )
        assert cat.asset_type == "index_etf_put"
        assert cat.price_bucket == "moderate"

    def test_nvda_call_expensive(self):
        cat = classify_trade("NVDA Nov 22, 2024 147.00 CALL", entry_price=12.00)
        assert cat.asset_type == "equity_call"
        assert cat.price_bucket == "expensive"

    def test_lunr_put_cheap(self):
        cat = classify_trade("LUNR Nov 15, 2024 9.00 PUT", entry_price=0.47)
        assert cat.asset_type == "equity_put"
        assert cat.price_bucket == "cheap"

    def test_stock_trade(self):
        cat = classify_trade("KAVL", entry_price=1.85)
        assert cat.asset_type == "equity_shares"
        assert cat.price_bucket == "n/a"

    def test_truncated_option_with_hint(self):
        """When symbol is just ticker but asset_type says stock_option."""
        cat = classify_trade("SPY", entry_price=1.50, asset_type_hint="stock_option")
        assert cat.asset_type == "index_etf"
        assert cat.price_bucket == "cheap"

    def test_all_index_symbols_recognized(self):
        for sym in INDEX_SYMBOLS:
            cat = classify_trade(f"{sym} Feb 24, 2026 100.00 CALL", entry_price=1.00)
            assert "index_etf" in cat.asset_type, f"{sym} not classified as index"


# -- OCC Symbol Parsing Tests --


class TestParseOccSymbol:
    def test_spy_call(self):
        result = parse_occ_symbol("SPY260220C00600000")
        assert result == {"underlying": "SPY", "option_type": "call", "strike": 600.0}

    def test_spy_put(self):
        result = parse_occ_symbol("SPY260220P00580000")
        assert result == {"underlying": "SPY", "option_type": "put", "strike": 580.0}

    def test_aapl_4char_root(self):
        result = parse_occ_symbol("AAPL260320C00200000")
        assert result is not None
        assert result["underlying"] == "AAPL"
        assert result["option_type"] == "call"
        assert result["strike"] == 200.0

    def test_fractional_strike(self):
        """LUNR with $9.50 strike -> 00009500."""
        result = parse_occ_symbol("LUNR251115P00009500")
        assert result is not None
        assert result["underlying"] == "LUNR"
        assert result["option_type"] == "put"
        assert result["strike"] == 9.5

    def test_non_occ_returns_none(self):
        assert parse_occ_symbol("SPY Feb 24, 2026 600.00 CALL") is None

    def test_plain_ticker_returns_none(self):
        assert parse_occ_symbol("AAPL") is None

    def test_lowercase_normalized(self):
        """Lowercase input should be uppercased and parsed."""
        result = parse_occ_symbol("spy260220c00600000")
        assert result is not None
        assert result["underlying"] == "SPY"

    def test_empty_string_returns_none(self):
        assert parse_occ_symbol("") is None


class TestClassifyOptionTypeOcc:
    """classify_option_type with OCC-format symbols."""

    def test_occ_call(self):
        assert classify_option_type("SPY260220C00600000") == "call"

    def test_occ_put(self):
        assert classify_option_type("QQQ260220P00500000") == "put"

    def test_human_readable_still_works(self):
        """Regression: human-readable format must still work."""
        assert classify_option_type("SPY Feb 24, 2026 600.00 CALL") == "call"
        assert classify_option_type("QQQ Dec 16, 2025 609.00 PUT") == "put"


class TestParseUnderlyingOcc:
    """parse_underlying with OCC-format symbols."""

    def test_occ_symbol(self):
        assert parse_underlying("SPY260220C00600000") == "SPY"

    def test_occ_aapl(self):
        assert parse_underlying("AAPL260320C00200000") == "AAPL"

    def test_human_readable_still_works(self):
        """Regression: human-readable format must still work."""
        assert parse_underlying("SPY Feb 24, 2026 600.00 CALL") == "SPY"


class TestClassifyTradeOcc:
    """End-to-end classify_trade with OCC symbols."""

    def test_spy_cheap_call(self):
        cat = classify_trade("SPY260220C00600000", entry_price=1.50)
        assert cat.asset_type == "index_etf_call"
        assert cat.price_bucket == "cheap"
        assert cat.key == "index_etf_call_cheap"

    def test_qqq_moderate_put(self):
        cat = classify_trade("QQQ260220P00500000", entry_price=3.50)
        assert cat.asset_type == "index_etf_put"
        assert cat.price_bucket == "moderate"

    def test_aapl_expensive_call(self):
        cat = classify_trade("AAPL260320C00200000", entry_price=12.00)
        assert cat.asset_type == "equity_call"
        assert cat.price_bucket == "expensive"

    def test_lunr_cheap_put(self):
        cat = classify_trade("LUNR251115P00009500", entry_price=0.47)
        assert cat.asset_type == "equity_put"
        assert cat.price_bucket == "cheap"

    def test_iwm_index_recognized(self):
        cat = classify_trade("IWM260220C00200000", entry_price=1.00)
        assert "index_etf" in cat.asset_type
