# Contributing

Development guidelines for the GUARDIAN exit management system.

## Setup

```bash
# Install dependencies
uv sync

# Configure environment
cp .env.template .env
# Edit .env with Tradier sandbox credentials (minimum for development)
```

## Running tests

```bash
# Unit tests (default, no credentials needed)
uv run pytest

# Integration tests (requires .env with sandbox credentials)
uv run pytest -m integration -v

# All tests
uv run pytest -m "" -v

# Specific module
uv run pytest tests/test_exit_manager.py -v

# Coverage
uv run pytest --cov=guardian --cov-report=term-missing
```

## Code style

| Tool | Command | Config |
|---|---|---|
| Linter | `uv run ruff check guardian/` | `pyproject.toml` |
| Type checker | `uv run mypy guardian/` | `pyproject.toml` |
| Line length | 100 characters | `pyproject.toml` |
| Target | Python 3.12 | `pyproject.toml` |

## Commit messages

This project uses [conventional commits](https://www.conventionalcommits.org/).

```
feat: add trailing stop activation for cheap options
fix: correct OCO bracket format for single-position accounts
docs: update VPS deployment guide with systemd hardening
test: add WebSocket reconnection stress tests
refactor: extract price source protocol from account monitor
```

The subject line should be lowercase, imperative, and under 72 characters.
The body (if needed) explains *why*, not *what*.

## Architecture principles

- **Async-first.** All I/O uses httpx and websockets. Never call synchronous
  I/O that blocks the event loop.
- **Pydantic configuration.** All config uses Pydantic models. Environment
  variables are loaded automatically via pydantic-settings.
- **Atomic persistence.** State files use write-to-tmp + `os.replace()` for
  crash safety. Never write state directly to the target path.
- **Dry-run mode.** Every order-mutating method must respect the `dry_run` flag.
  When dry-run is enabled, log the intended action but do not submit orders.
- **Protocol interfaces.** Use `Protocol` for service boundaries (e.g.,
  `PriceSource`). This enables structural typing and lightweight test doubles.
- **Module boundaries.** `tradier_client` owns HTTP, `account_monitor` owns
  WebSocket, `exit_manager` owns exit math. Do not cross these boundaries.

## What not to do

- Block the event loop with synchronous I/O
- Hardcode API tokens, account IDs, or server IP addresses
- Submit real orders when dry-run mode is enabled
- Skip tests or claim code works without running it
- Modify exit calculations without updating corresponding tests
- Change OCO bracket format without verifying against Tradier's indexed key spec

## Pull request checklist

Before submitting:

- [ ] `uv run pytest` passes (all unit tests)
- [ ] `uv run ruff check guardian/` reports no issues
- [ ] `uv run mypy guardian/` reports no new errors
- [ ] No credentials, tokens, or IP addresses in committed files
- [ ] Dry-run mode respected on any new order-mutating methods
- [ ] Documentation updated if behavior changed
