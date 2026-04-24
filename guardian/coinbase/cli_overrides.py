"""
Session-scoped config mutations driven by CLI flags.

Applied after `load_coinbase_config` and before the event loop starts, so
the operator can narrow scope (`--only`, `--skip`) or disable per-instrument
TP ladders (`--disable-ladder`) without editing YAML for a one-off session.

Pure module: no I/O, no argparse. Mutates the passed-in
`CoinbaseGuardianConfig.instruments` dict in place. Unit-testable without
invoking `run_coinbase_guardian.main()`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from guardian.coinbase.config import CoinbaseGuardianConfig

logger = logging.getLogger("guardian.coinbase.cli_overrides")


class CliOverrideError(ValueError):
    """Raised for invalid CLI override arguments (unknown keys, mutually
    exclusive flags combined). Caller should log CRITICAL and exit non-zero
    rather than proceed with a partially-applied override."""


def apply_cli_overrides(
    config: CoinbaseGuardianConfig,
    *,
    only: str | None = None,
    skip: str | None = None,
    disable_ladder: str | None = None,
) -> None:
    """Mutate `config.instruments` per CLI flags.

    Args:
        only: comma-separated instrument keys to keep; all others removed.
            Mutually exclusive with `skip`.
        skip: comma-separated instrument keys to remove.
        disable_ladder: None leaves ladders untouched. "" (bare flag, no
            value) disables every instrument's TP ladder. Comma-separated
            keys disable only those.

    Raises:
        CliOverrideError: `only` and `skip` both non-empty, or any key
            references an instrument not present in `config.instruments`.
    """
    only_keys = _parse_csv(only)
    skip_keys = _parse_csv(skip)

    if only_keys and skip_keys:
        raise CliOverrideError("--only and --skip are mutually exclusive (use one or the other)")

    if only_keys:
        _require_known_keys(only_keys, config.instruments, "--only")
        drop = [k for k in config.instruments if k not in only_keys]
        for k in drop:
            config.instruments.pop(k)
        logger.info("CLI --only kept instruments: %s", sorted(config.instruments))

    if skip_keys:
        _require_known_keys(skip_keys, config.instruments, "--skip")
        for k in skip_keys:
            config.instruments.pop(k, None)
        logger.info("CLI --skip removed instruments: %s", sorted(skip_keys))

    if disable_ladder is not None:
        targets = _parse_csv(disable_ladder)
        if targets:
            _require_known_keys(targets, config.instruments, "--disable-ladder")
            for key in targets:
                config.instruments[key].ratchet.tp_ladder = None
            logger.info("CLI --disable-ladder applied to: %s", sorted(targets))
        else:
            # Bare flag with no value: disable across all remaining instruments.
            for key in config.instruments:
                config.instruments[key].ratchet.tp_ladder = None
            logger.info(
                "CLI --disable-ladder applied to ALL instruments (%d)",
                len(config.instruments),
            )


def _parse_csv(value: str | None) -> list[str]:
    if value is None or value == "":
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _require_known_keys(
    keys: Iterable[str],
    instruments: dict,
    flag_name: str,
) -> None:
    unknown = sorted(k for k in keys if k not in instruments)
    if unknown:
        raise CliOverrideError(
            f"{flag_name} references unknown instrument key(s): {unknown}. "
            f"Known keys: {sorted(instruments.keys())}"
        )
