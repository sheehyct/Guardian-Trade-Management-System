"""Generate a human-readable trade report from JSONL journal files.

Reads trade_journal.jsonl (Tradier options) and coinbase_journal.jsonl
(Coinbase FCM futures), then writes a markdown report to docs/TRADE_LOG.md.

Usage:
    uv run python scripts/generate_trade_report.py
    uv run python scripts/generate_trade_report.py --output docs/TRADE_LOG.md
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


def _fmt_pnl(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"${value:+.2f}"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:+.1f}%"


def _fmt_hold(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return "N/A"
    minutes = seconds / 60
    if minutes < 60:
        return f"{minutes:.0f}m"
    hours = minutes / 60
    return f"{hours:.1f}h"


def _fmt_price(value: float | None) -> str:
    if value is None:
        return "N/A"
    if abs(value) >= 100:
        return f"${value:,.2f}"
    return f"${value:.4f}"


def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _compute_stats(trades: list[dict], pnl_key: str = "pnl_dollars") -> dict:
    if not trades:
        return {}
    pnls = [t.get(pnl_key) or t.get("realized_pnl") or 0.0 for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    return {
        "total": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(trades) if trades else 0,
        "total_pnl": sum(pnls),
        "avg_pnl": sum(pnls) / len(pnls),
        "best": max(pnls) if pnls else 0,
        "worst": min(pnls) if pnls else 0,
    }


def _tradier_section(trades: list[dict]) -> list[str]:
    lines = []
    lines.append("## Tradier Options")
    lines.append("")

    if not trades:
        lines.append("No trades recorded.")
        lines.append("")
        return lines

    stats = _compute_stats(trades, pnl_key="pnl_dollars")
    lines.append("### Summary")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    lines.append(f"| Total trades | {stats['total']} |")
    lines.append(f"| Wins / Losses | {stats['wins']} / {stats['losses']} |")
    lines.append(f"| Win rate | {stats['win_rate']:.0%} |")
    lines.append(f"| Total P&L | {_fmt_pnl(stats['total_pnl'])} |")
    lines.append(f"| Avg P&L per trade | {_fmt_pnl(stats['avg_pnl'])} |")
    lines.append(f"| Best trade | {_fmt_pnl(stats['best'])} |")
    lines.append(f"| Worst trade | {_fmt_pnl(stats['worst'])} |")
    lines.append("")

    lines.append("### Trades")
    lines.append("")
    lines.append("| Date | Symbol | Dir | Entry | Exit | P&L | P&L % | Exit Reason | Hold |")
    lines.append("|---|---|---|---|---|---|---|---|---|")

    for t in sorted(trades, key=lambda x: x.get("entry_time", ""), reverse=True):
        entry_time = t.get("entry_time", "")[:10]
        symbol = t.get("symbol", "?")
        direction = t.get("direction", "?")
        entry_px = _fmt_price(t.get("entry_price"))
        exit_px = _fmt_price(t.get("exit_price"))
        pnl = _fmt_pnl(t.get("pnl_dollars"))
        pnl_pct = _fmt_pct(t.get("pnl_percent"))
        reason = t.get("exit_reason", "?")
        hold = _fmt_hold(t.get("hold_duration_seconds"))
        lines.append(
            f"| {entry_time} | {symbol} | {direction} | {entry_px} | "
            f"{exit_px} | {pnl} | {pnl_pct} | {reason} | {hold} |"
        )

    lines.append("")
    return lines


def _coinbase_section(trades: list[dict]) -> list[str]:
    lines = []
    lines.append("## Coinbase FCM Futures")
    lines.append("")

    if not trades:
        lines.append("No trades recorded.")
        lines.append("")
        return lines

    stats = _compute_stats(trades, pnl_key="realized_pnl")
    lines.append("### Summary")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    lines.append(f"| Total trades | {stats['total']} |")
    lines.append(f"| Wins / Losses | {stats['wins']} / {stats['losses']} |")
    lines.append(f"| Win rate | {stats['win_rate']:.0%} |")
    lines.append(f"| Total P&L | {_fmt_pnl(stats['total_pnl'])} |")
    lines.append(f"| Avg P&L per trade | {_fmt_pnl(stats['avg_pnl'])} |")
    lines.append(f"| Best trade | {_fmt_pnl(stats['best'])} |")
    lines.append(f"| Worst trade | {_fmt_pnl(stats['worst'])} |")
    lines.append("")

    lines.append("### Trades")
    lines.append("")
    lines.append("| Date | Product | Side | Qty | Entry | Exit | P&L | Reason | Ratchets | Hold |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")

    for t in sorted(trades, key=lambda x: x.get("entry_time", ""), reverse=True):
        entry_time = t.get("entry_time", "")[:10]
        product = t.get("product_id", "?")
        side = t.get("side", "?")
        qty = t.get("quantity", "?")
        entry_px = _fmt_price(t.get("entry_price"))
        exit_px = _fmt_price(t.get("exit_price"))
        pnl = _fmt_pnl(t.get("realized_pnl"))
        reason = t.get("close_reason", "?")
        ratchets = t.get("ratchet_count", 0)
        hold = _fmt_hold(t.get("hold_duration_seconds"))
        lines.append(
            f"| {entry_time} | {product} | {side} | {qty} | {entry_px} | "
            f"{exit_px} | {pnl} | {reason} | {ratchets} | {hold} |"
        )

    lines.append("")
    return lines


def generate_report(
    tradier_path: Path,
    coinbase_path: Path,
) -> str:
    tradier_trades = _load_jsonl(tradier_path)
    coinbase_trades = _load_jsonl(coinbase_path)

    lines = []
    lines.append("# GUARDIAN Trade Log")
    lines.append("")
    lines.append(f"Auto-generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(
        f"Source: `{tradier_path.name}` ({len(tradier_trades)} trades), "
        f"`{coinbase_path.name}` ({len(coinbase_trades)} trades)"
    )
    lines.append("")
    lines.append("---")
    lines.append("")

    lines.extend(_tradier_section(tradier_trades))
    lines.append("---")
    lines.append("")
    lines.extend(_coinbase_section(coinbase_trades))
    lines.append("---")
    lines.append("")
    lines.append("## Notes")
    lines.append("")
    lines.append(
        "- Tradier P&L is calculated from option premium "
        "(entry_price - exit_price) * quantity * 100"
    )
    lines.append(
        "- Coinbase P&L is calculated from futures tick values (tick_size, tick_value per contract)"
    )
    lines.append(
        "- Exit prices for Coinbase 'closed_while_offline' trades "
        "are approximate (last known price between polls)"
    )
    lines.append("- Regenerate this file: `uv run python scripts/generate_trade_report.py`")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(
        description="Generate trade report from JSONL journals",
    )
    base = Path(__file__).parent.parent
    parser.add_argument(
        "--tradier-journal",
        type=Path,
        default=base / "trade_journal.jsonl",
    )
    parser.add_argument(
        "--coinbase-journal",
        type=Path,
        default=base / "coinbase_journal.jsonl",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=base / "docs" / "TRADE_LOG.md",
    )
    args = parser.parse_args()

    report = generate_report(args.tradier_journal, args.coinbase_journal)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report)
    print(f"Report written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
