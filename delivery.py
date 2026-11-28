"""Durable delivery from the transaction log to an independent evidence store."""
import sqlite3
from contextlib import closing
from pathlib import Path


class EvidenceStore:
    def __init__(self, path):
        self.path = path
        self.destination = "file:" + str(Path(path).resolve())
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS received (
                sequence INTEGER PRIMARY KEY,
                operation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS by_operation ON received(operation_id, sequence)")

    def receive(self, event):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("INSERT OR IGNORE INTO received VALUES (?, ?, ?, ?)", tuple(event))

    def incidents(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                row[0] for row in db.execute("""
                    SELECT operation_id FROM received
                    WHERE kind IN ('Gateway timeout', 'Rejected')
                    GROUP BY operation_id ORDER BY MAX(sequence) DESC LIMIT 100
                """)
            ]

    def inspect(self, key):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            events = [dict(row) for row in db.execute(
                "SELECT * FROM received WHERE operation_id=? ORDER BY sequence", (key,)
            )]
        terminal = {event["kind"] for event in events}
        if "Deduction recorded" in terminal:
            status = "Committed"
            advice = "Check the original result. Creating a new request could deduct stock again."
            evidence = [e["sequence"] for e in events if e["kind"] == "Deduction recorded"]
        elif "Rejected" in terminal:
            status = "Rejected"
            advice = "This attempt was rejected. Verify stock before retrying."
            evidence = [e["sequence"] for e in events if e["kind"] == "Rejected"]
        else:
            status = "Unknown"
            advice = "No terminal event has arrived. Check the source before retrying."
            evidence = []
        return dict(status=status, advice=advice, evidence=evidence, events=events)


def deliver(inventory, receiver, *, after_receive=None):
    """Acknowledge only after the receiver commits. Replays reuse the source ID."""
    with closing(inventory.connect()) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS delivery_receipts (
            destination TEXT NOT NULL, sequence INTEGER NOT NULL, PRIMARY KEY(destination, sequence)
        )""")
        events = db.execute("""
            SELECT sequence, operation_id, kind, detail FROM events
            WHERE NOT EXISTS (SELECT 1 FROM delivery_receipts
                              WHERE destination=? AND delivery_receipts.sequence=events.sequence)
            ORDER BY sequence LIMIT 250
        """, (receiver.destination,)).fetchall()
        db.commit()
        for event in events:
            receiver.receive(event)
            if after_receive is not None:
                after_receive(event)
            db.execute("INSERT INTO delivery_receipts VALUES (?, ?) ON CONFLICT DO NOTHING",
                       (receiver.destination, event["sequence"]))
            db.commit()
    return len(events)
