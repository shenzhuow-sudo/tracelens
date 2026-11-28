"""Check stock and committed outbox records against an inventory source snapshot."""
import json
from contextlib import closing
from pathlib import Path

from server import ROOT, open_inventory


def reconcile(inventory, opening_stock=100):
    with closing(inventory.connect()) as db, db:
        inventory.begin_read(db)
        actual = db.execute("SELECT stock FROM inventory WHERE id=1").fetchone()[0]
        deducted = db.execute("SELECT COALESCE(SUM(quantity), 0) FROM operations").fetchone()[0]
        missing_or_duplicate = [row[0] for row in db.execute("""
            SELECT o.id
            FROM operations AS o
            LEFT JOIN events AS e ON e.operation_id=o.id AND e.kind='Deduction recorded'
            GROUP BY o.id HAVING COUNT(e.sequence) <> 1 ORDER BY o.id
        """)]
        orphaned = [row[0] for row in db.execute("""
            SELECT DISTINCT e.operation_id FROM events AS e
            LEFT JOIN operations AS o ON o.id=e.operation_id
            WHERE e.kind='Deduction recorded' AND o.id IS NULL
            ORDER BY e.operation_id
        """)]
    expected = opening_stock - deducted
    return dict(healthy=actual == expected and not (missing_or_duplicate or orphaned),
                actual_stock=actual, expected_stock=expected, deducted_units=deducted,
                missing_or_duplicate_events=missing_or_duplicate, orphaned_events=orphaned)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "demo.sqlite3")
    args = parser.parse_args()
    if not args.source.is_file():
        import os
        if not os.environ.get("TRACELENS_POSTGRES_DSN"):
            parser.error("inventory database does not exist")
    result = reconcile(open_inventory(args.source))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["healthy"] else 1)
