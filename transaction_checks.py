"""Backend acceptance checks for atomic writes and idempotency conflicts."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from server import open_inventory
from reconcile import reconcile


def rollback_check(folder, postgres):
    inventory = open_inventory(folder / "rollback.sqlite3")
    with closing(inventory.connect()) as db, db:
        if postgres:
            db.execute("""
                CREATE FUNCTION fail_outbox() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'injected outbox failure'; END;
                $$
            """)
            db.execute("""
                CREATE TRIGGER fail_outbox BEFORE INSERT ON events
                FOR EACH ROW WHEN (NEW.kind = 'Deduction recorded')
                EXECUTE FUNCTION fail_outbox()
            """)
        else:
            db.execute("""
                CREATE TRIGGER fail_outbox BEFORE INSERT ON events
                WHEN NEW.kind = 'Deduction recorded'
                BEGIN SELECT RAISE(ABORT, 'injected outbox failure'); END
            """)
    try:
        inventory.submit("recovery", 5, False)
    except Exception as error:
        if "injected outbox failure" not in str(error):
            raise
    else:
        raise AssertionError("Expected the outbox insert to fail")
    assert inventory.inspect("recovery") == dict(stock=100, committed=False, events=[])
    with closing(inventory.connect()) as db, db:
        db.execute("DROP TRIGGER fail_outbox ON events" if postgres else "DROP TRIGGER fail_outbox")
    assert inventory.submit("recovery", 5, False)[0] == 200
    state = inventory.inspect("recovery")
    assert state["stock"] == 95 and state["committed"]
    assert sum(row["kind"] == "Deduction recorded" for row in state["events"]) == 1
    return dict(stock_after_failed_write=100, committed_events_after_failure=0,
                stock_after_retry=95, successful_deductions=1)


def conflicting_requests(folder):
    inventory = open_inventory(folder / "conflict.sqlite3")
    start = Barrier(32)

    def submit(i):
        quantity = 1 + i % 2
        if i < 32:
            start.wait(timeout=10)
        return quantity, inventory.submit("shared-key", quantity, False)

    with ThreadPoolExecutor(max_workers=32) as pool:
        results = list(pool.map(submit, range(200)))
    winners = {quantity for quantity, (status, _) in results if status == 200}
    assert len(winners) == 1
    winning_quantity = winners.pop()
    accepted, rejected, new = 0, 0, 0
    for quantity, (status, body) in results:
        if quantity == winning_quantity:
            assert status == 200
            accepted += 1
            new += not body["replayed"]
        else:
            assert status == 409 and "already used" in body["error"]
            rejected += 1
    assert (accepted, rejected, new) == (100, 100, 1)
    assert inventory.inspect("shared-key")["stock"] == 100 - winning_quantity
    return dict(submissions=200, workers=32, payload_conflicts=rejected,
                replays=accepted - new, deductions=new)


def rejected_idempotency(folder):
    inventory = open_inventory(folder / "rejection.sqlite3")
    assert inventory.submit("consume", 95, False)[0] == 200
    assert inventory.submit("insufficient", 6, False)[0] == 409
    assert inventory.submit("insufficient", 1, False)[0] == 409
    assert inventory.submit("insufficient", 6, False)[1]["replayed"]
    state = inventory.inspect("insufficient")
    assert state["stock"] == 5 and not state["committed"]
    assert [event["kind"] for event in state["events"]] == ["Request received", "Rejected"]
    return dict(stock=5, duplicate_rejection_events=0, conflicting_payload_rejected=True)


def reconciliation_check(folder):
    inventory = open_inventory(folder / "reconcile.sqlite3")
    inventory.submit("order-1", 3, False)
    assert reconcile(inventory)["healthy"]
    with closing(inventory.connect()) as db, db:
        db.execute("UPDATE inventory SET stock=96")
        db.execute("DELETE FROM events WHERE kind='Deduction recorded'")
        db.execute("INSERT INTO events(operation_id, kind, detail) VALUES ('orphan', 'Deduction recorded', 'test')")
    report = reconcile(inventory)
    assert report["actual_stock"] == 96 and report["expected_stock"] == 97
    assert report["missing_or_duplicate_events"] == ["order-1"]
    assert report["orphaned_events"] == ["orphan"] and not report["healthy"]
    return report


if __name__ == "__main__":
    postgres = bool(os.environ.get("TRACELENS_POSTGRES_DSN"))
    with TemporaryDirectory() as work:
        folder = Path(work)
        print(json.dumps(dict(
            storage="postgresql" if postgres else "sqlite",
            rollback=rollback_check(folder, postgres),
            key_conflict=conflicting_requests(folder),
            rejected_request=rejected_idempotency(folder),
            reconciliation=reconciliation_check(folder),
        ), indent=2))
