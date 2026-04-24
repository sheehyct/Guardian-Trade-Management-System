"""
Validate the Phase 1.6 regime tagger fix against burn-in tick logs.

Replays raw ticks (ts_ms, product_id, price) from ``data/tick_logs/`` through a
fresh :class:`RegimeTagger` and prints the resulting ``atr_pct_bucket`` and
``max_5m_pct_bucket`` distributions per product. The baked-in tags in the
JSONL files come from the pre-fix tagger and are ignored.

Success gate (Phase 1.6): for each product with at least one completed 5-min
bar of coverage, neither bucket is stuck at 0% or 100% once warm-up ticks
(where both fields are still ``None``) are excluded. Exits 1 on a degenerate
distribution so this can be gated in CI.

Usage:
    uv run python scripts/validate_regime_tagger_phase1_6.py
    uv run python scripts/validate_regime_tagger_phase1_6.py --dates 2026-04-20,2026-04-21
    uv run python scripts/validate_regime_tagger_phase1_6.py --log-dir data/tick_logs
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from guardian.coinbase.config import load_coinbase_config
from guardian.coinbase.regime_tagger import RegimeTagger

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOG_DIR = REPO_ROOT / "data" / "tick_logs"
DEFAULT_DATES = ("2026-04-20", "2026-04-21")

BUCKETS = ("low", "med", "high", None)


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--log-dir",
        type=Path,
        default=DEFAULT_LOG_DIR,
        help="Directory containing *.jsonl tick logs (default: data/tick_logs)",
    )
    p.add_argument(
        "--dates",
        default=",".join(DEFAULT_DATES),
        help="Comma-separated list of YYYY-MM-DD dates to include (default: burn-in dates)",
    )
    return p.parse_args()


def _iter_tick_files(log_dir: Path, dates: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for date in dates:
        files.extend(sorted(log_dir.glob(f"*_{date}.jsonl")))
    return files


def _replay_file(
    path: Path,
    per_product: dict[str, dict],
    threshold_lookup=None,
) -> None:
    """Feed a file's raw ticks through a per-product RegimeTagger instance."""
    # Keep a per-product tagger so state carries across days for the same product
    # (but not across products in the same file).
    tick_count = 0
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            product_id = rec["product_id"]
            ts_ms = int(rec["ts_ms"])
            price = float(rec["price"])

            bucket = per_product.setdefault(
                product_id,
                {
                    "tagger": RegimeTagger(threshold_lookup=threshold_lookup),
                    "atr_counts": Counter(),
                    "max_counts": Counter(),
                    "total_ticks": 0,
                },
            )
            snap = bucket["tagger"].tag(product_id, price, ts_ms)
            bucket["atr_counts"][snap.atr_pct_bucket] += 1
            bucket["max_counts"][snap.max_5m_pct_bucket] += 1
            bucket["total_ticks"] += 1
            tick_count += 1

    print(f"  {path.name:<55s} {tick_count:>8d} ticks")


def _render_distribution(title: str, counts: Counter) -> tuple[str, bool]:
    """Return a pretty line and whether the post-warmup distribution is degenerate."""
    total = sum(counts.values())
    warm_total = total - counts[None]
    parts = []
    degenerate = False
    if warm_total > 0:
        warm_pcts: dict[str, float] = {}
        for b in ("low", "med", "high"):
            pct = 100.0 * counts[b] / warm_total if warm_total > 0 else 0.0
            warm_pcts[b] = pct
            parts.append(f"{b}={counts[b]:>7d} ({pct:5.1f}%)")
        none_pct = 100.0 * counts[None] / total if total > 0 else 0.0
        parts.append(f"None={counts[None]:>6d} ({none_pct:5.1f}% of total)")
        # Degenerate if any bucket is at 0% or 100% of the WARM ticks.
        values = list(warm_pcts.values())
        if max(values) >= 100.0 or (
            min(values) <= 0.0 and max(values) > 0.0 and len([v for v in values if v > 0.0]) < 2
        ):
            # "All 100% in one bucket" OR "only one non-zero bucket" -> degenerate.
            degenerate = True
    else:
        parts.append("(no warm ticks: tagger never finalized a 5-min bar)")
        degenerate = True
    return f"  {title:<22s} " + "  ".join(parts), degenerate


def main() -> int:
    args = _parse_args()
    dates = tuple(d.strip() for d in args.dates.split(",") if d.strip())
    files = _iter_tick_files(args.log_dir, dates)

    if not files:
        print(f"ERROR: No tick logs found in {args.log_dir} for dates {dates}")
        return 2

    # Load live YAML config so per-instrument thresholds apply during replay.
    config = load_coinbase_config()

    def _lookup(product_id: str) -> tuple[float, float] | None:
        inst = config.instruments.get(product_id)
        if inst is None:
            prefix = product_id.split("-")[0]
            inst = config.instruments.get(prefix)
        if inst is None and "-" in product_id:
            parts = product_id.split("-")
            if len(parts) >= 2:
                inst = config.instruments.get(f"{parts[0]}-{parts[1]}")
        if inst is None or inst.regime is None:
            return None
        return inst.regime.atr_pct_thresholds

    print(
        f"Replaying {len(files)} tick log file(s) from {args.log_dir} for dates {', '.join(dates)}:"
    )
    per_product: dict[str, dict] = {}
    # Group files by product so the same tagger spans consecutive days per product.
    files_by_product: dict[str, list[Path]] = defaultdict(list)
    for f in files:
        # Filename shape: <PRODUCT_ID>_<YYYY-MM-DD>.jsonl
        product_id = f.stem.rsplit("_", 1)[0]
        files_by_product[product_id].append(f)
    for product_id, product_files in sorted(files_by_product.items()):
        thresholds = _lookup(product_id)
        threshold_note = (
            f" [thresholds: low<{thresholds[0]}%, med<{thresholds[1]}%]"
            if thresholds is not None
            else " [thresholds: defaults 0.5/1.5%]"
        )
        print(f"\n[{product_id}]{threshold_note}")
        for f in sorted(product_files):
            _replay_file(f, per_product, threshold_lookup=_lookup)

    # Print distributions.
    print("\n" + "=" * 80)
    print("Bucket distributions (post-warm-up warm ticks + None share of total)")
    print("=" * 80)
    any_degenerate = False
    for product_id in sorted(per_product.keys()):
        data = per_product[product_id]
        print(f"\n[{product_id}] total_ticks={data['total_ticks']:,}")
        atr_line, atr_deg = _render_distribution("atr_pct_bucket", data["atr_counts"])
        max_line, max_deg = _render_distribution("max_5m_pct_bucket", data["max_counts"])
        print(atr_line)
        print(max_line)
        if atr_deg or max_deg:
            any_degenerate = True
            bad = []
            if atr_deg:
                bad.append("atr_pct_bucket")
            if max_deg:
                bad.append("max_5m_pct_bucket")
            print(f"  -> DEGENERATE: {', '.join(bad)}")

    print("\n" + "=" * 80)
    if any_degenerate:
        print("FAIL: At least one product has a degenerate bucket distribution.")
        print("      Phase 1.6 success gate NOT met; investigate thresholds or lookback.")
        return 1
    print("PASS: All products show non-degenerate bucket distributions.")
    print("      Phase 1.6 success gate met for the provided dates.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
