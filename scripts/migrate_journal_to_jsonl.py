"""One-time migration: convert JSON array journals to JSONL format."""

import json
import sys
from pathlib import Path

MIGRATIONS = [
    ("trade_journal.json", "trade_journal.jsonl"),
    ("coinbase_journal.json", "coinbase_journal.jsonl"),
]


def migrate(src: Path, dst: Path) -> int:
    """Convert a JSON array file to JSONL. Returns number of records migrated."""
    if not src.exists():
        print(f"  SKIP: {src} does not exist")
        return 0
    if dst.exists():
        print(f"  SKIP: {dst} already exists (will not overwrite)")
        return 0

    with open(src) as f:
        data = json.load(f)

    if not isinstance(data, list):
        print(f"  ERROR: {src} is not a JSON array (got {type(data).__name__})")
        return 0

    with open(dst, "w") as f:
        for record in data:
            f.write(json.dumps(record) + "\n")

    print(f"  OK: {src} -> {dst} ({len(data)} records)")
    return len(data)


def main():
    base = Path(__file__).parent.parent
    total = 0
    for src_name, dst_name in MIGRATIONS:
        src = base / src_name
        dst = base / dst_name
        print(f"Migrating {src_name}:")
        total += migrate(src, dst)
    print(f"\nDone. {total} total records migrated.")
    return 0 if total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
