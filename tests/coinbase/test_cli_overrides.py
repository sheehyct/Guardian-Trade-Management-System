"""Unit tests for guardian.coinbase.cli_overrides.apply_cli_overrides.

Pure-function tests: build a CoinbaseGuardianConfig, call the function,
assert on the mutated instruments dict. No argparse, no script invocation.
"""

import pytest

from guardian.coinbase.cli_overrides import CliOverrideError, apply_cli_overrides
from guardian.coinbase.config import (
    CoinbaseApiConfig,
    CoinbaseGuardianConfig,
    InstrumentConfig,
    RatchetParams,
    TPLadderRung,
)


def _ratchet_with_ladder() -> RatchetParams:
    return RatchetParams(
        ratchet_step=50,
        sl_trail_ratio=0.6,
        breakeven_threshold=50,
        breakeven_buffer=5,
        max_ratchets=10,
        tp_ladder=[
            TPLadderRung(ticks=100, qty_pct=0.5),
            TPLadderRung(ticks=200, qty_pct=0.5),
        ],
    )


def _instrument(name: str = "Test", with_ladder: bool = True) -> InstrumentConfig:
    return InstrumentConfig(
        display_name=name,
        tick_size=0.01,
        tick_value=1.0,
        default_tp_ticks=100,
        default_sl_ticks=50,
        ratchet=(
            _ratchet_with_ladder()
            if with_ladder
            else RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.6,
                breakeven_threshold=50,
                breakeven_buffer=5,
                max_ratchets=10,
            )
        ),
    )


@pytest.fixture
def three_instrument_config(tmp_path) -> CoinbaseGuardianConfig:
    """Config with GOL, SLR, BIP all carrying TP ladders."""
    return CoinbaseGuardianConfig(
        api=CoinbaseApiConfig(),
        state_file=tmp_path / "s.json",
        trade_journal_path=tmp_path / "j.jsonl",
        log_dir=tmp_path / "logs",
        health_file=tmp_path / "h.json",
        instruments={
            "GOL": _instrument("Gold"),
            "SLR": _instrument("Silver"),
            "BIP": _instrument("Bitcoin"),
        },
    )


# ---------------------------------------------------------------------------
# --only
# ---------------------------------------------------------------------------


def test_only_keeps_specified_instruments(three_instrument_config):
    apply_cli_overrides(three_instrument_config, only="GOL,SLR")
    assert set(three_instrument_config.instruments) == {"GOL", "SLR"}


def test_only_single_key(three_instrument_config):
    apply_cli_overrides(three_instrument_config, only="BIP")
    assert set(three_instrument_config.instruments) == {"BIP"}


def test_only_unknown_key_raises(three_instrument_config):
    with pytest.raises(CliOverrideError, match="--only"):
        apply_cli_overrides(three_instrument_config, only="XYZ")


def test_only_with_whitespace_is_parsed(three_instrument_config):
    """Operator-friendly: `--only "GOL, SLR"` (space after comma) must work."""
    apply_cli_overrides(three_instrument_config, only="GOL, SLR")
    assert set(three_instrument_config.instruments) == {"GOL", "SLR"}


# ---------------------------------------------------------------------------
# --skip
# ---------------------------------------------------------------------------


def test_skip_removes_specified_instruments(three_instrument_config):
    apply_cli_overrides(three_instrument_config, skip="BIP")
    assert set(three_instrument_config.instruments) == {"GOL", "SLR"}


def test_skip_multiple_keys(three_instrument_config):
    apply_cli_overrides(three_instrument_config, skip="GOL,BIP")
    assert set(three_instrument_config.instruments) == {"SLR"}


def test_skip_unknown_key_raises(three_instrument_config):
    with pytest.raises(CliOverrideError, match="--skip"):
        apply_cli_overrides(three_instrument_config, skip="XYZ")


# ---------------------------------------------------------------------------
# Mutual exclusion
# ---------------------------------------------------------------------------


def test_only_and_skip_both_set_raises(three_instrument_config):
    with pytest.raises(CliOverrideError, match="mutually exclusive"):
        apply_cli_overrides(three_instrument_config, only="GOL", skip="BIP")


# ---------------------------------------------------------------------------
# --disable-ladder
# ---------------------------------------------------------------------------


def test_disable_ladder_bare_disables_all(three_instrument_config):
    """Bare `--disable-ladder` (empty-string const from argparse) disables
    the ladder on every remaining instrument."""
    apply_cli_overrides(three_instrument_config, disable_ladder="")
    for key in three_instrument_config.instruments:
        assert three_instrument_config.instruments[key].ratchet.tp_ladder is None


def test_disable_ladder_targeted(three_instrument_config):
    apply_cli_overrides(three_instrument_config, disable_ladder="GOL")
    assert three_instrument_config.instruments["GOL"].ratchet.tp_ladder is None
    # Non-targeted instruments keep their ladders
    assert three_instrument_config.instruments["SLR"].ratchet.tp_ladder is not None
    assert three_instrument_config.instruments["BIP"].ratchet.tp_ladder is not None


def test_disable_ladder_none_leaves_ladders_untouched(three_instrument_config):
    apply_cli_overrides(three_instrument_config, disable_ladder=None)
    for key in three_instrument_config.instruments:
        assert three_instrument_config.instruments[key].ratchet.tp_ladder is not None


def test_disable_ladder_unknown_key_raises(three_instrument_config):
    with pytest.raises(CliOverrideError, match="--disable-ladder"):
        apply_cli_overrides(three_instrument_config, disable_ladder="XYZ")


# ---------------------------------------------------------------------------
# Composition (the realistic VPS-less local flow)
# ---------------------------------------------------------------------------


def test_only_with_disable_ladder_targeted_same_key(three_instrument_config):
    """`--only GOL --disable-ladder GOL`: narrow scope and drop ladder."""
    apply_cli_overrides(three_instrument_config, only="GOL", disable_ladder="GOL")
    assert set(three_instrument_config.instruments) == {"GOL"}
    assert three_instrument_config.instruments["GOL"].ratchet.tp_ladder is None


def test_only_with_disable_ladder_bare_disables_filtered(three_instrument_config):
    """`--only GOL,SLR --disable-ladder` disables ladder on the two remaining
    instruments only (BIP was filtered out and doesn't matter)."""
    apply_cli_overrides(three_instrument_config, only="GOL,SLR", disable_ladder="")
    assert set(three_instrument_config.instruments) == {"GOL", "SLR"}
    assert three_instrument_config.instruments["GOL"].ratchet.tp_ladder is None
    assert three_instrument_config.instruments["SLR"].ratchet.tp_ladder is None


def test_disable_ladder_targeting_dropped_instrument_raises(three_instrument_config):
    """`--skip GOL --disable-ladder GOL` must raise: after --skip is applied,
    GOL is no longer in the instruments dict so --disable-ladder cannot
    target it. Fail loudly rather than silently ignore."""
    with pytest.raises(CliOverrideError, match="--disable-ladder"):
        apply_cli_overrides(three_instrument_config, skip="GOL", disable_ladder="GOL")


# ---------------------------------------------------------------------------
# Empty / no-op cases
# ---------------------------------------------------------------------------


def test_no_flags_is_identity(three_instrument_config):
    before = set(three_instrument_config.instruments)
    apply_cli_overrides(three_instrument_config)
    assert set(three_instrument_config.instruments) == before
    # All ladders still set
    for key in three_instrument_config.instruments:
        assert three_instrument_config.instruments[key].ratchet.tp_ladder is not None


def test_only_empty_string_is_no_op(three_instrument_config):
    """Defensive: an empty --only (e.g. `--only ""`) must not wipe the dict."""
    apply_cli_overrides(three_instrument_config, only="")
    assert set(three_instrument_config.instruments) == {"GOL", "SLR", "BIP"}
