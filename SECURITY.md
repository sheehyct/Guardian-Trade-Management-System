# Security Policy

## Credential Handling

GUARDIAN requires API credentials to interact with brokerage accounts. These credentials must be handled with care:

- **All credentials are loaded from environment variables**, either set directly or via a `.env` file.
- **Never commit credentials to version control.** The `.gitignore` file excludes `.env` by default.
- **Set restrictive file permissions** on any `.env` file: `chmod 600 .env` on Linux/macOS.
- **Rotate credentials immediately** if you suspect they have been exposed.

## API Keys

| Variable | Purpose | Risk Level | Notes |
|----------|---------|------------|-------|
| `TRADIER_API_TOKEN` | Tradier brokerage API access | **HIGH** | Grants order placement and account query access |
| `TRADIER_ACCOUNT_ID` | Tradier account identifier | LOW | Not sensitive on its own; cannot be used without the API token |
| `COINBASE_API_KEY_NAME` | Coinbase Advanced Trade API key identifier | **HIGH** | Grants trading access to Coinbase FCM futures |
| `COINBASE_API_KEY_SECRET` | Coinbase EC private key for request signing | **CRITICAL** | Full signing authority; treat as a private key |

### Key Management Best Practices

- Generate API keys with the **minimum required permissions** (trading only, no withdrawal access).
- Use separate API keys for sandbox/paper and live environments.
- Store the Coinbase EC private key as a single-line escaped string in `.env` or use a secrets manager.
- Never log, print, or expose API keys in error messages or stack traces.

## Deployment Security

When deploying GUARDIAN on a server (e.g., VPS), the following hardening measures are recommended:

### systemd Service Hardening

The included `deploy/guardian.service` file enables several security features:

- `ProtectSystem=strict` -- mounts the filesystem as read-only except for explicitly allowed paths.
- `NoNewPrivileges=true` -- prevents the process from gaining additional privileges.
- `PrivateTmp=true` -- provides a private `/tmp` directory isolated from other processes.
- `ReadWritePaths=/opt/guardian` -- restricts write access to only the application directory.

### Dedicated User

Run GUARDIAN under a dedicated, unprivileged system user:

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin guardian
```

### Network Access

GUARDIAN requires outbound HTTPS access to:

- `api.tradier.com` / `sandbox.tradier.com` (Tradier API)
- `api.coinbase.com` (Coinbase Advanced Trade API)
- `ws.tradier.com` (Tradier WebSocket streaming)

No inbound ports are required. Configure firewall rules accordingly.

### File Permissions

```bash
# Application directory
sudo chown -R guardian:guardian /opt/guardian
sudo chmod 750 /opt/guardian

# Environment file (contains credentials)
sudo chmod 600 /opt/guardian/.env
```

## Vulnerability Reporting

If you discover a security vulnerability in GUARDIAN, please report it responsibly:

1. **Do not open a public issue.** Security vulnerabilities should not be disclosed publicly until a fix is available.
2. **Use GitHub Security Advisories.** Navigate to the repository's Security tab and select "Report a vulnerability" to submit a private advisory.
3. **Include details.** Provide a clear description of the vulnerability, steps to reproduce, and potential impact.

Reports will be acknowledged within 72 hours. Fixes will be prioritized based on severity.

## Scope

This security policy covers the GUARDIAN codebase and its deployment configurations. It does not cover:

- Third-party brokerage API security (Tradier, Coinbase)
- Operating system or infrastructure security beyond the recommendations above
- Network security between your system and brokerage endpoints
