"""Reproduce lost acknowledgement over HTTP and forced sender restart."""
import json
import math
import time
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from collector import CollectorUnavailable, HttpEvidenceStore
from delivery import deliver
from server import open_inventory

ROOT = Path(__file__).resolve().parent


def clock():
    return time.clock_gettime(time.CLOCK_MONOTONIC)


def sender(mode, source, endpoint, started=None):
    inventory = open_inventory(source)
    receiver = HttpEvidenceStore(endpoint)
    if mode == "drop":
        try:
            deliver(inventory, receiver)
        except CollectorUnavailable:
            # The parent kills this process, leaving the event unacknowledged.
            print("ack missing", flush=True)
            signal.pause()
        raise AssertionError("Expected the receiver to close the connection")
    started = float(started)
    elapsed = []

    def record_ack(_event):
        elapsed.append(clock() - started)

    while deliver(inventory, receiver, after_receive=record_ack):
        pass
    print(json.dumps(elapsed))


def verify(folder):
    source, target = folder / "source.sqlite3", folder / "receiver.sqlite3"
    inventory = open_inventory(source)
    for index in range(100):
        assert inventory.submit(f"request-{index}", 1, False)[0] == 200
    with subprocess.Popen(
        [sys.executable, str(ROOT / "collector.py"), "--db", str(target), "--port", "0", "--drop-first-ack"],
        stdout=subprocess.PIPE, text=True,
    ) as collector:
        try:
            port = int(collector.stdout.readline())
            endpoint = f"http://127.0.0.1:{port}"
            argv = [sys.executable, str(ROOT / "integration.py")]
            with subprocess.Popen(
                [*argv, "drop", str(source), endpoint], stdout=subprocess.PIPE, text=True,
            ) as first:
                try:
                    assert first.stdout.readline().strip() == "ack missing"
                    with closing(sqlite3.connect(target)) as db:
                        assert db.execute("SELECT COUNT(*) FROM received").fetchone() == (1,)
                    with closing(inventory.connect()) as db:
                        assert db.execute("SELECT COUNT(*) FROM delivery_receipts").fetchone()[0] == 0
                finally:
                    first.kill()
                    assert first.wait(timeout=5) == -signal.SIGKILL
            def restart():
                command = [*argv, "replay", str(source), endpoint, str(clock())]
                return json.loads(subprocess.check_output(command, timeout=20))

            timings = restart()
            assert len(timings) == 200 and min(timings) >= 0
            pending = len(restart())
            assert pending == 0
            with closing(inventory.connect()) as original, closing(sqlite3.connect(target)) as received:
                expected = [tuple(row) for row in original.execute("SELECT * FROM events ORDER BY sequence")]
                actual = received.execute("SELECT * FROM received ORDER BY sequence").fetchall()
                assert actual == expected
            assert HttpEvidenceStore(endpoint).inspect("request-0")["status"] == "Committed"
            p95 = sorted(timings)[math.ceil(.95 * len(timings)) - 1]
            return dict(receive_attempts=len(timings) + 1, persisted_events=len(actual),
                        duplicate_rows=0, pending_after_second_restart=pending,
                        p95_restart_to_http_ack_seconds=round(p95, 4))
        finally:
            collector.terminate()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sender(*sys.argv[1:])
    else:
        with TemporaryDirectory() as work:
            print(json.dumps(verify(Path(work)), indent=2))
