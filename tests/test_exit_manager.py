"""Tests for the ExitManager module."""

from datetime import datetime

import pytest
from unittest.mock import AsyncMock, MagicMock

from guardian.config import ExitRules, GuardianConfig
from guardian.exit_manager import ExitBracket, ExitManager
from guardian.exit_profile_manager import ExitProfileManager
from guardian.tradier_client import TradierAPIError
from guardian.vix_monitor import VixMonitor, VixRegime


class TestCalculateExits:
    """Tests for ExitManager.calculate_exits."""

    def test_standard_entry(self, guardian_config, mock_fill_event):
        """$5.00 entry: target=$6.00 (20%), stop=$4.50 (10%)."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        bracket = manager.calculate_exits(mock_fill_event)

        assert bracket.position_symbol == "SPY260220C00600000"
        assert bracket.entry_price == 5.00
        assert bracket.entry_quantity == 1
        assert bracket.profit_target_price == 6.00
        assert bracket.stop_loss_price == 4.50
        assert bracket.status == "pending"

    def test_penny_option_rounding(self, guardian_config):
        """$0.50 entry should round correctly."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        fill = {
            "avg_fill_price": 0.50,
            "exec_quantity": 3.0,
            "option_symbol": "SPY260220P00580000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.entry_price == 0.50
        assert bracket.entry_quantity == 3
        assert bracket.profit_target_price == 0.60  # 0.50 * 1.20
        assert bracket.stop_loss_price == 0.45  # 0.50 * 0.90

    def test_custom_exit_rules(self, guardian_config):
        """Custom 30% target, 15% stop."""
        custom_rules = ExitRules(profit_target_pct=0.30, stop_loss_pct=0.15)
        config = guardian_config.model_copy(update={"exit_rules": custom_rules})
        manager = ExitManager(config, MagicMock(), MagicMock())

        fill = {
            "avg_fill_price": 10.00,
            "exec_quantity": 2.0,
            "option_symbol": "AAPL260320C00200000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.profit_target_price == 13.00  # 10.00 * 1.30
        assert bracket.stop_loss_price == 8.50  # 10.00 * 0.85

    def test_uses_option_symbol_when_available(self, guardian_config, mock_fill_event):
        """Should prefer option_symbol over symbol."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        bracket = manager.calculate_exits(mock_fill_event)

        assert bracket.position_symbol == "SPY260220C00600000"

    def test_falls_back_to_symbol(self, guardian_config):
        """Should fall back to symbol when option_symbol is missing."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        fill = {
            "avg_fill_price": 5.00,
            "exec_quantity": 1.0,
            "symbol": "SPY",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.position_symbol == "SPY"


class TestSubmitBracket:
    """Tests for ExitManager.submit_bracket."""

    @pytest.mark.asyncio
    async def test_submit_bracket_sets_order_ids(
        self, guardian_config, mock_oco_response, mock_oco_order_detail
    ):
        """submit_bracket should POST OCO, then GET order detail for leg IDs."""
        mock_client = MagicMock()
        mock_client.place_oco_order = AsyncMock(return_value=mock_oco_response)
        mock_client.get_order = AsyncMock(return_value=mock_oco_order_detail)

        manager = ExitManager(guardian_config, mock_client, MagicMock())

        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )

        result = await manager.submit_bracket(bracket)

        mock_client.place_oco_order.assert_called_once_with(
            option_symbol="SPY260220C00600000",
            quantity=1,
            profit_limit_price=6.00,
            stop_price=4.50,
        )
        mock_client.get_order.assert_called_once_with(99999)
        assert result.profit_order_id == 100001
        assert result.stop_order_id == 100002
        assert result.status == "active"


    @pytest.mark.asyncio
    async def test_submit_bracket_dry_run_uses_synthetic_ids(self, guardian_config):
        """In dry-run mode, submit_bracket assigns synthetic IDs without GET."""
        dry_config = guardian_config.model_copy(update={"dry_run": True})
        mock_client = MagicMock()
        mock_client.place_oco_order = AsyncMock(
            return_value={"dry_run": True, "method": "POST", "path": "/v1/accounts/..."}
        )

        manager = ExitManager(dry_config, mock_client, MagicMock())

        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )

        result = await manager.submit_bracket(bracket)

        assert result.oco_order_id == 0
        assert result.profit_order_id == 0
        assert result.stop_order_id == 0
        assert result.status == "active"
        mock_client.get_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_submit_bracket_normalizes_single_leg_dict(self, guardian_config):
        """Tradier single-leg dict response is normalized to list."""
        mock_client = MagicMock()
        mock_client.place_oco_order = AsyncMock(
            return_value={"order": {"id": 99999, "status": "ok"}}
        )
        # Tradier returns single leg as dict (not list) when only one leg exists
        mock_client.get_order = AsyncMock(return_value={
            "id": 99999,
            "leg": {"id": 100001, "type": "limit", "side": "sell_to_close"},
        })

        manager = ExitManager(guardian_config, mock_client, MagicMock())

        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )

        result = await manager.submit_bracket(bracket)

        assert result.profit_order_id == 100001
        assert result.stop_order_id is None  # only one leg

    @pytest.mark.asyncio
    async def test_submit_bracket_identifies_legs_by_type(
        self, guardian_config, mock_oco_response
    ):
        """Legs are identified by type field, not position in the list."""
        mock_client = MagicMock()
        mock_client.place_oco_order = AsyncMock(return_value=mock_oco_response)
        # Return legs in reversed order (stop first, limit second)
        mock_client.get_order = AsyncMock(return_value={
            "id": 99999,
            "leg": [
                {"id": 200, "type": "stop", "side": "sell_to_close"},
                {"id": 100, "type": "limit", "side": "sell_to_close"},
            ],
        })

        manager = ExitManager(guardian_config, mock_client, MagicMock())

        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )

        result = await manager.submit_bracket(bracket)

        assert result.profit_order_id == 100  # limit leg
        assert result.stop_order_id == 200  # stop leg


class TestHandleNewFill:
    """Tests for ExitManager.handle_new_fill orchestration."""

    @pytest.mark.asyncio
    async def test_handle_new_fill_full_flow(
        self, guardian_config, mock_fill_event, mock_oco_response, mock_oco_order_detail
    ):
        """handle_new_fill should calculate, submit, and track."""
        mock_client = MagicMock()
        mock_client.place_oco_order = AsyncMock(return_value=mock_oco_response)
        mock_client.get_order = AsyncMock(return_value=mock_oco_order_detail)
        mock_tracker = MagicMock()

        manager = ExitManager(guardian_config, mock_client, mock_tracker)

        bracket = await manager.handle_new_fill(mock_fill_event)

        # Verify bracket was calculated correctly
        assert bracket.entry_price == 5.00
        assert bracket.profit_target_price == 6.00
        assert bracket.stop_loss_price == 4.50

        # Verify bracket was submitted
        assert bracket.status == "active"
        assert bracket.profit_order_id == 100001
        assert bracket.stop_order_id == 100002

        # Verify tracker was called
        mock_tracker.add_position.assert_called_once_with(bracket)


class TestFlattenAll:
    """Tests for ExitManager.flatten_all."""

    def _make_bracket(self, symbol="SPY260320C00600000", qty=1,
                      profit_id=100001, stop_id=100002):
        return ExitBracket(
            position_symbol=symbol,
            entry_price=5.00,
            entry_quantity=qty,
            profit_target_price=6.00,
            stop_loss_price=4.50,
            profit_order_id=profit_id,
            stop_order_id=stop_id,
            status="active",
        )

    @pytest.mark.asyncio
    async def test_flatten_cancels_and_sells(self, guardian_config):
        """flatten_all cancels both OCO legs then submits market sell."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(return_value=True)
        mock_client.place_market_order = AsyncMock(
            return_value={"order": {"id": 200001}}
        )

        bracket = self._make_bracket()
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = [bracket]

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        assert flattened == ["SPY260320C00600000"]
        mock_client.cancel_order.assert_any_call(100001)
        mock_client.cancel_order.assert_any_call(100002)
        mock_client.place_market_order.assert_called_once_with(
            option_symbol="SPY260320C00600000",
            quantity=1,
            side="sell_to_close",
        )
        mock_tracker.remove_position.assert_called_once_with("SPY260320C00600000")

    @pytest.mark.asyncio
    async def test_flatten_no_positions(self, guardian_config):
        """flatten_all with no active positions returns empty list."""
        mock_client = MagicMock()
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = []

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        assert flattened == []
        mock_client.cancel_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_flatten_ignores_400_on_cancel(self, guardian_config):
        """400 errors from cancel_order are silently ignored (already gone)."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(
            side_effect=TradierAPIError(400, "order already cancelled")
        )
        mock_client.place_market_order = AsyncMock(
            return_value={"order": {"id": 200002}}
        )

        bracket = self._make_bracket(symbol="QQQ260320C00500000")
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = [bracket]

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        assert flattened == ["QQQ260320C00500000"]
        mock_client.place_market_order.assert_called_once()

    @pytest.mark.asyncio
    async def test_flatten_continues_after_sell_failure(self, guardian_config):
        """If one position's market sell fails, others still proceed."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(return_value=True)

        # Market sell fails for FAIL_SYM, succeeds for OK_SYM
        async def sell_side_effect(option_symbol, quantity, side):
            if option_symbol == "FAIL_SYM":
                raise TradierAPIError(500, "server error")
            return {"order": {"id": 200003}}

        mock_client.place_market_order = AsyncMock(side_effect=sell_side_effect)

        bracket1 = self._make_bracket(symbol="FAIL_SYM", profit_id=1, stop_id=2)
        bracket2 = self._make_bracket(symbol="OK_SYM", profit_id=3, stop_id=4)
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = [bracket1, bracket2]

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        assert "FAIL_SYM" not in flattened
        assert "OK_SYM" in flattened

    @pytest.mark.asyncio
    async def test_flatten_sells_even_when_cancel_fails(self, guardian_config):
        """Cancel errors do not prevent market sell attempt."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(
            side_effect=TradierAPIError(500, "server error")
        )
        mock_client.place_market_order = AsyncMock(
            return_value={"order": {"id": 200004}}
        )

        bracket = self._make_bracket()
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = [bracket]

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        # Market sell should still have been attempted despite cancel failures
        assert len(flattened) == 1
        mock_client.place_market_order.assert_called_once()

    @pytest.mark.asyncio
    async def test_flatten_multiple_positions(self, guardian_config):
        """All active positions are closed in a single flatten_all call."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(return_value=True)
        mock_client.place_market_order = AsyncMock(
            return_value={"order": {"id": 200004}}
        )

        brackets = [
            self._make_bracket(symbol="SPY260320C00600000", profit_id=1, stop_id=2),
            self._make_bracket(symbol="QQQ260320P00500000", profit_id=3, stop_id=4),
            self._make_bracket(symbol="IWM260320C00200000", profit_id=5, stop_id=6),
        ]
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = brackets

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        assert len(flattened) == 3
        assert mock_client.place_market_order.call_count == 3
        assert mock_client.cancel_order.call_count == 6  # 2 legs x 3 brackets


class TestProfileAwareExits:
    """Tests for profile-driven exit calculation."""

    def test_spy_cheap_call_uses_profile(self, guardian_config):
        """$1.50 SPY call should get 30% target / 50% stop from profiles."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.profit_target_price == 1.95  # 1.50 * 1.30
        assert bracket.stop_loss_price == 0.75  # 1.50 * 0.50
        assert bracket.profile_key == "index_etf_call_cheap"

    def test_equity_shares_uses_profile(self, guardian_config):
        """Stock trade should get 10% target / 8% stop."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 50.00,
            "exec_quantity": 10.0,
            "symbol": "KAVL",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.profit_target_price == 55.00  # 50.00 * 1.10
        assert bracket.stop_loss_price == 46.00  # 50.00 * 0.92
        assert bracket.profile_key == "equity_shares"

    def test_unknown_category_falls_to_default_profile(self, guardian_config):
        """Unknown category falls back to default profile (20%/15%)."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        # A plain ticker with no option_symbol -> equity_shares
        # But let's test with a category that would hit default
        # by using a symbol that's not in profiles.
        # equity_call_expensive is not in the YAML, falls to default
        fill = {
            "avg_fill_price": 10.00,
            "exec_quantity": 1.0,
            "option_symbol": "TSLA260220C00900000",
        }
        bracket = manager.calculate_exits(fill)
        # TSLA is equity_call, $10 is expensive -> equity_call_expensive
        # Not in YAML -> falls to default (20%/15%)
        assert bracket.profit_target_price == 12.00  # 10.00 * 1.20
        assert bracket.stop_loss_price == 8.50  # 10.00 * 0.85
        assert bracket.profile_key == "equity_call_expensive"

    def test_fallback_to_config_without_profile_manager(self, guardian_config):
        """Without profile_manager, uses config.exit_rules (V1 behavior)."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        # V1 defaults: 20% target, 10% stop
        assert bracket.profit_target_price == 1.80
        assert bracket.stop_loss_price == 1.35
        assert bracket.profile_key is None

    def test_profile_key_stored_on_bracket(self, guardian_config):
        """profile_key should be stored on the bracket."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 0.50,
            "exec_quantity": 3.0,
            "option_symbol": "SPY260220P00580000",
        }
        bracket = manager.calculate_exits(fill)
        assert bracket.profile_key == "index_etf_put_cheap"

    def test_none_profile_key_without_manager(self, guardian_config):
        """profile_key should be None when no profile manager."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        fill = {
            "avg_fill_price": 5.00,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)
        assert bracket.profile_key is None

    def test_empty_profiles_falls_to_config(self, guardian_config, tmp_path):
        """Empty profile manager falls back to config defaults."""
        empty_path = tmp_path / "empty.yaml"
        empty_path.write_text("")
        pm = ExitProfileManager(profiles_path=empty_path)
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        # Falls through to config.exit_rules: 20% / 10%
        assert bracket.profit_target_price == 1.80
        assert bracket.stop_loss_price == 1.35
        assert bracket.profile_key is None

    def test_equity_put_cheap_profile(self, guardian_config):
        """equity_put_cheap should get 35% target / 40% stop."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 1.00,
            "exec_quantity": 5.0,
            "option_symbol": "LUNR251115P00009500",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.profit_target_price == 1.35  # 1.00 * 1.35
        assert bracket.stop_loss_price == 0.60  # 1.00 * 0.60
        assert bracket.profile_key == "equity_put_cheap"


class TestVixRegimeAwareExits:
    """Tests for VIX regime-driven exit calculation."""

    def _make_vix_monitor(self, regime: VixRegime, vix_level: float):
        """Create a mock VixMonitor with fixed regime and level."""
        monitor = MagicMock(spec=VixMonitor)
        monitor.current_regime = regime
        monitor.current_vix = vix_level
        return monitor

    def test_elevated_vix_lowers_target_for_index_call(self, guardian_config):
        """VIX=20 (elevated): SPY cheap call target drops from 30% to 20%."""
        pm = ExitProfileManager()
        vix = self._make_vix_monitor(VixRegime.ELEVATED, 20.0)
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm, vix_monitor=vix)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.profit_target_price == 1.80  # 1.50 * 1.20
        assert bracket.stop_loss_price == 0.90  # 1.50 * 0.60
        assert bracket.vix_regime == "elevated"
        assert bracket.vix_at_entry == 20.0

    def test_elevated_vix_lowers_target_for_index_put(self, guardian_config):
        """VIX=19 (elevated): SPY cheap put target drops from 35% to 20%."""
        pm = ExitProfileManager()
        vix = self._make_vix_monitor(VixRegime.ELEVATED, 19.0)
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm, vix_monitor=vix)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220P00580000",
        }
        bracket = manager.calculate_exits(fill)

        # Elevated override: 20% target, 40% stop (cheap = < $2.00)
        assert bracket.profit_target_price == 1.80  # 1.50 * 1.20
        assert bracket.stop_loss_price == 0.90  # 1.50 * 0.60
        assert bracket.vix_regime == "elevated"

    def test_dangerous_vix_uses_tighter_params(self, guardian_config):
        """VIX=25 (dangerous): even lower targets (15%/35%)."""
        pm = ExitProfileManager()
        vix = self._make_vix_monitor(VixRegime.DANGEROUS, 25.0)
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm, vix_monitor=vix)
        fill = {
            "avg_fill_price": 1.00,
            "exec_quantity": 2.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.profit_target_price == 1.15  # 1.00 * 1.15
        assert bracket.stop_loss_price == 0.65  # 1.00 * 0.65
        assert bracket.vix_regime == "dangerous"
        assert bracket.vix_at_entry == 25.0

    def test_normal_vix_uses_base_profile(self, guardian_config):
        """VIX=16 (normal): no override, base profile applies."""
        pm = ExitProfileManager()
        vix = self._make_vix_monitor(VixRegime.NORMAL, 16.0)
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm, vix_monitor=vix)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        # Normal regime: base profile (30% target, 50% stop)
        assert bracket.profit_target_price == 1.95  # 1.50 * 1.30
        assert bracket.stop_loss_price == 0.75  # 1.50 * 0.50
        assert bracket.vix_regime == "normal"
        assert bracket.vix_at_entry == 16.0

    def test_equity_unaffected_by_elevated_vix(self, guardian_config):
        """VIX=20 (elevated): equity options have no regime override."""
        pm = ExitProfileManager()
        vix = self._make_vix_monitor(VixRegime.ELEVATED, 20.0)
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm, vix_monitor=vix)
        fill = {
            "avg_fill_price": 1.00,
            "exec_quantity": 5.0,
            "option_symbol": "LUNR251115P00009500",
        }
        bracket = manager.calculate_exits(fill)

        # equity_put_cheap base: 35% target, 40% stop (no elevated override)
        assert bracket.profit_target_price == 1.35
        assert bracket.stop_loss_price == 0.60
        assert bracket.vix_regime == "elevated"

    def test_no_vix_monitor_returns_none_fields(self, guardian_config):
        """Without vix_monitor, vix fields are None (backward compat)."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.vix_regime is None
        assert bracket.vix_at_entry is None
        # Base profile still works
        assert bracket.profit_target_price == 1.95


class TestExitBracketPriceFields:
    """Tests for MFE/MAE price monitoring fields on ExitBracket."""

    def test_price_fields_default_to_none(self):
        """New brackets should have all price monitoring fields as None."""
        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )
        assert bracket.mfe_price is None
        assert bracket.mae_price is None
        assert bracket.mfe_pct is None
        assert bracket.mae_pct is None
        assert bracket.current_price is None
        assert bracket.last_price_update is None

    def test_price_fields_can_be_set(self):
        """Price monitoring fields should be settable after creation."""
        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )
        bracket.mfe_price = 6.50
        bracket.mae_price = 4.20
        bracket.mfe_pct = 0.30
        bracket.mae_pct = -0.16
        bracket.current_price = 5.75
        bracket.last_price_update = datetime(2026, 3, 1, 14, 30)

        assert bracket.mfe_price == 6.50
        assert bracket.mae_price == 4.20
        assert bracket.mfe_pct == 0.30
        assert bracket.mae_pct == -0.16
        assert bracket.current_price == 5.75
        assert bracket.last_price_update == datetime(2026, 3, 1, 14, 30)


class TestTrailingStopFields:
    """Tests for trailing stop fields on ExitBracket."""

    def test_trailing_fields_default_values(self):
        """New brackets should have trailing fields at safe defaults."""
        bracket = ExitBracket(
            position_symbol="SPY260220C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.00,
            stop_loss_price=4.50,
        )
        assert bracket.trailing_stop_active is False
        assert bracket.trailing_stop_price is None
        assert bracket.trailing_activation_pct is None
        assert bracket.trailing_distance_pct is None
        assert bracket.trailing_activated_at is None
        assert bracket.trailing_stop_order_id is None

    def test_trailing_params_stored_from_profile(self, guardian_config):
        """calculate_exits with profile should store trailing params."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        fill = {
            "avg_fill_price": 1.50,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        # index_etf_call_cheap: trailing_stop_enabled=true,
        # trailing_stop_activation_pct=0.10, trailing_stop_distance_pct=0.15
        assert bracket.trailing_activation_pct == 0.10
        assert bracket.trailing_distance_pct == 0.15

    def test_trailing_params_none_when_disabled(self, guardian_config):
        """Profiles with trailing_stop_enabled=false should not set params."""
        pm = ExitProfileManager()
        manager = ExitManager(guardian_config, MagicMock(), MagicMock(),
                              profile_manager=pm)
        # equity_shares has trailing_stop_enabled: false
        fill = {
            "avg_fill_price": 50.00,
            "exec_quantity": 10.0,
            "symbol": "KAVL",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.trailing_activation_pct is None
        assert bracket.trailing_distance_pct is None

    def test_trailing_params_none_without_profile_manager(self, guardian_config):
        """Without profile manager, trailing params are None (V1 compat)."""
        manager = ExitManager(guardian_config, MagicMock(), MagicMock())
        fill = {
            "avg_fill_price": 5.00,
            "exec_quantity": 1.0,
            "option_symbol": "SPY260220C00600000",
        }
        bracket = manager.calculate_exits(fill)

        assert bracket.trailing_activation_pct is None
        assert bracket.trailing_distance_pct is None


class TestFlattenAllWithTrailing:
    """Tests for flatten_all cancelling trailing stop orders."""

    def _make_trailing_bracket(self):
        return ExitBracket(
            position_symbol="SPY260320C00600000",
            entry_price=5.00,
            entry_quantity=1,
            profit_target_price=6.50,
            stop_loss_price=2.50,
            profit_order_id=100001,
            stop_order_id=100002,
            trailing_stop_order_id=300001,
            status="trailing",
            trailing_stop_active=True,
        )

    @pytest.mark.asyncio
    async def test_flatten_cancels_trailing_stop(self, guardian_config):
        """flatten_all should cancel trailing_stop_order_id in addition to OCO legs."""
        mock_client = MagicMock()
        mock_client.cancel_order = AsyncMock(return_value=True)
        mock_client.place_market_order = AsyncMock(
            return_value={"order": {"id": 200001}}
        )

        bracket = self._make_trailing_bracket()
        mock_tracker = MagicMock()
        mock_tracker.get_active_positions.return_value = [bracket]

        manager = ExitManager(guardian_config, mock_client, mock_tracker)
        flattened = await manager.flatten_all()

        assert flattened == ["SPY260320C00600000"]
        # Should cancel all three order IDs
        mock_client.cancel_order.assert_any_call(100001)
        mock_client.cancel_order.assert_any_call(100002)
        mock_client.cancel_order.assert_any_call(300001)
