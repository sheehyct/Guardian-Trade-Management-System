# GUARDIAN VPS Deployment Guide

Deploy GUARDIAN as a systemd service on any Ubuntu 22.04+ server (cloud VPS recommended).

## Prerequisites

- Ubuntu 22.04+ (tested on 22.04 LTS)
- Python 3.12+
- Funded Tradier brokerage account with production API token

## 1. Install uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
sudo cp ~/.local/bin/uv /usr/local/bin/uv
```

## 2. Create system user

```bash
sudo useradd --system --shell /usr/sbin/nologin --create-home --home-dir /opt/guardian guardian
```

## 3. Clone repository

```bash
sudo git clone https://github.com/sheehyct/Guardian-Trade-Management-System.git /opt/guardian
sudo chown -R guardian:guardian /opt/guardian
```

## 4. Install dependencies

```bash
cd /opt/guardian
sudo -u guardian /usr/local/bin/uv sync --no-dev
```

## 5. Configure environment

```bash
sudo cp deploy/.env.template /opt/guardian/.env
sudo chown guardian:guardian /opt/guardian/.env
sudo chmod 600 /opt/guardian/.env
sudo nano /opt/guardian/.env  # Fill in TRADIER_API_TOKEN and TRADIER_ACCOUNT_ID
```

Review and customize `guardian_config.yaml` if needed (exit percentages, VIX thresholds, etc.).

## 6. Dry-run verification

Test that GUARDIAN starts and connects without placing real orders:

```bash
sudo -u guardian /usr/local/bin/uv run python scripts/run_guardian.py --dry-run
```

Watch for:
- "GUARDIAN EXIT MANAGEMENT SYSTEM - ACTIVE" banner
- "Mode: LIVE (DRY-RUN)" confirmation
- No import errors or credential failures

Press Ctrl+C to stop after verifying.

## 7. Install systemd service

```bash
sudo cp deploy/guardian.service /etc/systemd/system/guardian.service
sudo systemctl daemon-reload
sudo systemctl enable guardian
```

## 8. Install logrotate

```bash
sudo cp deploy/guardian-logrotate /etc/logrotate.d/guardian
```

Verify syntax: `sudo logrotate --debug /etc/logrotate.d/guardian`

## 9. Start and verify

```bash
sudo systemctl start guardian
sudo systemctl status guardian
```

Check logs:
```bash
journalctl -u guardian -f
```

Check health file (should show `status: "running"` with fresh `last_heartbeat`):
```bash
cat /opt/guardian/guardian_health.json | python3 -m json.tool
```

## 10. Monitoring setup

### Health check script

```bash
python3 /opt/guardian/deploy/check_health.py
echo $?  # 0 = healthy, 1 = unhealthy
```

### Optional cron watchdog

Auto-restart GUARDIAN if unhealthy for 2 consecutive checks:

```bash
sudo crontab -u root -e
```

Add:
```cron
*/2 * * * * /usr/bin/python3 /opt/guardian/deploy/check_health.py || systemctl restart guardian
```

## 11. Update procedure

```bash
cd /opt/guardian
sudo -u guardian git pull
sudo -u guardian /usr/local/bin/uv sync --no-dev
sudo systemctl restart guardian
sudo systemctl status guardian
journalctl -u guardian --since "1 min ago"
```

## 12. Troubleshooting

| Symptom | Diagnosis | Fix |
|---------|-----------|-----|
| Service won't start | `journalctl -u guardian -n 50` | Check logs for import/credential errors |
| Health file stale | `cat guardian_health.json` | Check if process is running: `systemctl status guardian` |
| "Permission denied" | Wrong file ownership | `sudo chown -R guardian:guardian /opt/guardian` |
| WebSocket disconnects | Network/Tradier issues | Check `journalctl -u guardian` for reconnect attempts |
| High memory usage | Unlikely (<100 MB normal) | `systemctl restart guardian` |
| Orders not placing | Dry-run mode or sandbox | Verify `.env`: `TRADIER_SANDBOX=false`, no `--dry-run` flag |
| "scope-stream" error | Sandbox + WebSocket | Set `price_monitor.backend: rest` in config |
| Stale after market close | Normal — no fills to process | Heartbeat still updates; health check passes |
