"""Local TraceLens demo. Run with python3 server.py."""
import json
import re
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class Inventory:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inventory (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    stock INTEGER NOT NULL CHECK (stock >= 0)
                );
                INSERT OR IGNORE INTO inventory VALUES (1, 100);
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    quantity INTEGER NOT NULL,
                    remaining INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY,
                    operation_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def submit(self, key, quantity, simulate_timeout):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()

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

            event("Request received", f"Requested {quantity} units.")
            changed = db.execute(
                "UPDATE inventory SET stock=stock-? WHERE id=1 AND stock>=?",
                (quantity, quantity),
            )
            if not changed.rowcount:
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
            db.execute("BEGIN")
            stock = db.execute("SELECT stock FROM inventory WHERE id=1").fetchone()[0]
            operation = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
            events = db.execute(
                "SELECT sequence, kind, detail FROM events WHERE operation_id=? ORDER BY sequence",
                (key,),
            ).fetchall()
        return {"stock": stock, "committed": operation is not None, "events": [dict(e) for e in events]}


def handler_for(inventory):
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
            elif self.path.startswith("/api/operations/"):
                self.respond(200, inventory.inspect(self.path.rsplit("/", 1)[-1]))
            else:
                self.respond(404, {"error": "Not found."})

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


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 8765), handler_for(Inventory(ROOT / "demo.sqlite3"))) as server:
        print("TraceLens listening on http://127.0.0.1:8765", flush=True)
        server.serve_forever()
