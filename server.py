"""Local TraceLens demo. Run with python3 server.py."""
import json
import os
import re
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from delivery import EvidenceStore, deliver
from assistant import explain
from collector import CollectorUnavailable, HttpEvidenceStore

ROOT = Path(__file__).resolve().parent


SCHEMA = tuple(statement.strip() for statement in """
CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    stock INTEGER NOT NULL CHECK (stock >= 0)
);
INSERT INTO inventory VALUES (1, 100) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY,
    quantity INTEGER NOT NULL,
    remaining INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rejected_operations (
    id TEXT PRIMARY KEY,
    quantity INTEGER NOT NULL CHECK (quantity > 0)
);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY,
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
""".split(";") if statement.strip())


class Inventory:
    def __init__(self, path):
        self.path = path
        self.initialize()

    def initialize(self):
        with closing(self.connect()) as db, db:
            for statement in SCHEMA:
                db.execute(statement)

    def begin_write(self, db):
        db.execute("BEGIN IMMEDIATE")

    def begin_read(self, db):
        db.execute("BEGIN")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def submit(self, key, quantity, simulate_timeout):
        with closing(self.connect()) as db, db:
            self.begin_write(db)
            existing = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()

            rejected = db.execute(
                "SELECT quantity FROM rejected_operations WHERE id=?", (key,)
            ).fetchone()

            def event(kind, detail, connection=db):
                connection.execute(
                    "INSERT INTO events(operation_id, kind, detail) VALUES (?, ?, ?)",
                    (key, kind, detail),
                )

            if existing:
                if existing["quantity"] != quantity:
                    return 409, {"error": "This request ID was already used for another quantity."}
                event("Retry replayed", "Original result returned without deducting stock again.")
                return 200, {"remaining": existing["remaining"], "replayed": True}

            if rejected:
                if rejected["quantity"] != quantity:
                    return 409, {"error": "This request ID was already used for another quantity."}
                return 409, {"error": "Insufficient inventory.", "replayed": True}

            event("Request received", f"Requested {quantity} units.")
            changed = db.execute(
                "UPDATE inventory SET stock=stock-? WHERE id=1 AND stock>=?",
                (quantity, quantity),
            )
            if not changed.rowcount:
                db.execute("INSERT INTO rejected_operations VALUES (?, ?)", (key, quantity))
                event("Rejected", "Insufficient inventory. No deduction was made by this attempt.")
                return 409, {"error": "Insufficient inventory."}
            remaining = db.execute("SELECT stock FROM inventory WHERE id=1").fetchone()[0]
            db.execute("INSERT INTO operations VALUES (?, ?, ?)", (key, quantity, remaining))
            event("Deduction recorded", f"Deducted {quantity} units. Stock after commit: {remaining}.")
        if simulate_timeout:
            with closing(self.connect()) as db, db:
                event("Gateway timeout", "Simulated HTTP 504 after the transaction committed.", db)
            return 504, {"error": "Simulated gateway timeout. Check the original request."}
        return 200, {"remaining": remaining, "replayed": False}

    def inspect(self, key):
        with closing(self.connect()) as db, db:
            self.begin_read(db)
            stock = db.execute("SELECT stock FROM inventory WHERE id=1").fetchone()[0]
            operation = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
            events = db.execute(
                "SELECT sequence, kind, detail FROM events WHERE operation_id=? ORDER BY sequence",
                (key,),
            ).fetchall()
        return {"stock": stock, "committed": operation is not None, "events": [dict(e) for e in events]}


def open_inventory(path):
    dsn = os.environ.get("TRACELENS_POSTGRES_DSN")
    if dsn:
        from postgres_store import PostgresInventory
        return PostgresInventory(path, dsn)
    return Inventory(path)


def handler_for(inventory, receiver=None):
    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, payload, mime="application/json"):
            data = json.dumps(payload).encode() if mime == "application/json" else payload
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self.respond(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif receiver and self.path == "/api/incidents":
                self.read_collector(receiver.incidents)
            elif receiver and self.path.startswith("/api/explanations/"):
                key = self.path.rsplit("/", 1)[-1]
                if not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", key):
                    self.respond(400, {"error": "Invalid request ID."})
                else:
                    self.read_collector(lambda: explain(receiver.inspect(key)))
            elif receiver and self.path.startswith("/api/incidents/"):
                self.read_collector(receiver.inspect, self.path.rsplit("/", 1)[-1])
            elif self.path.startswith("/api/operations/"):
                self.respond(200, inventory.inspect(self.path.rsplit("/", 1)[-1]))
            else:
                self.respond(404, {"error": "Not found."})

        def read_collector(self, method, *args):
            try:
                result = method(*args)
            except CollectorUnavailable:
                self.respond(503, {"error": "The evidence receiver is unavailable."})
            else:
                self.respond(200, result)

        def do_POST(self):
            if self.path != "/api/outbound":
                self.respond(404, {"error": "Not found."})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 4096:
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                key, quantity, timeout = data["id"], data["quantity"], data["simulateTimeout"]
                if (not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", key)
                        or type(quantity) is not int or not 1 <= quantity <= 100
                        or type(timeout) is not bool):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self.respond(400, {"error": "Invalid request ID, quantity or simulation flag."})
                return
            self.respond(*inventory.submit(key, quantity, timeout))

    return Handler


def relay(inventory, receiver, stop):
    while not stop.is_set():
        try:
            if deliver(inventory, receiver):
                continue
        except (sqlite3.OperationalError, CollectorUnavailable) as error:
            print(f"Delivery paused: {error}", flush=True)
        stop.wait(0.2)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--data-dir", type=Path, default=ROOT)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--collector", help="HTTP URL of the independent evidence collector")
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    inventory = open_inventory(args.data_dir / "demo.sqlite3")
    receiver = HttpEvidenceStore(args.collector) if args.collector else EvidenceStore(args.data_dir / "evidence.sqlite3")
    stop = Event()
    with ThreadingHTTPServer((args.host, args.port), handler_for(inventory, receiver)) as server:
        worker = Thread(target=relay, args=(inventory, receiver, stop), daemon=True)
        worker.start()
        print(f"TraceLens listening on http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        finally:
            stop.set()
            worker.join()
