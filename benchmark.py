"""Reproduce local concurrency and SIGKILL recovery results on macOS/Linux."""
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from delivery import EvidenceStore, deliver
from server import open_inventory


def worker(mode, folder):
    inventory = open_inventory(folder / "source.sqlite3")
    receiver = EvidenceStore(folder / "destination.sqlite3")

    def crash():
        os.kill(os.getpid(), signal.SIGKILL)

    if mode == "before-send":
        crash()
    if mode == "before-ack":
        deliver(inventory, receiver, after_receive=lambda event: crash())
    start = float(sys.argv[3])
    latencies = []
    while deliver(inventory, receiver, after_receive=lambda event: latencies.append(time.clock_gettime(time.CLOCK_MONOTONIC) - start)):
        pass
    print(json.dumps(latencies))


def concurrent_submissions(folder):
    inventory = open_inventory(folder / "concurrency.sqlite3")
    barrier = Barrier(32)

    def submit(index):
        if index < 32:
            barrier.wait(timeout=10)
        return inventory.submit("same-operation", 1, True)

    with ThreadPoolExecutor(max_workers=32) as pool:
        statuses = [status for status, body in pool.map(submit, range(1000))]
    result = inventory.inspect("same-operation")
    deductions = sum(e["kind"] == "Deduction recorded" for e in result["events"])
    assert statuses.count(504) == 1 and statuses.count(200) == 999
    assert deductions == 1 and result["stock"] == 99
    return dict(submissions=len(statuses), workers=32, deductions=deductions, final_stock=result["stock"])


def competing_operations(folder):
    inventory = open_inventory(folder / "contention.sqlite3")

    def submit(index):
        return inventory.submit(f"competing-{index}", 1, False)[0]

    with ThreadPoolExecutor(max_workers=32) as pool:
        statuses = list(pool.map(submit, range(250)))
    with closing(inventory.connect()) as db:
        deductions = db.execute("SELECT COUNT(*) FROM operations").fetchone()[0]
    stock = inventory.inspect("missing")["stock"]
    assert statuses.count(200) == deductions == 100
    assert statuses.count(409) == 150 and stock == 0
    return dict(submissions=250, workers=32, deductions=deductions, rejected=150, final_stock=stock)


def recovery(root):
    latencies, attempts, persisted = [], 0, 0
    for mode in ("before-send", "before-ack"):
        folder = root / mode
        folder.mkdir()
        inventory = open_inventory(folder / "source.sqlite3")
        for i in range(50):
            assert inventory.submit(f"outbound-{i}", 1, False)[0] == 200
        invocation = [sys.executable, str(Path(__file__).resolve())]
        killed = subprocess.run([*invocation, mode, str(folder)], timeout=10)
        assert killed.returncode == -signal.SIGKILL
        with closing(sqlite3.connect(folder / "destination.sqlite3")) as db:
            before = db.execute("SELECT COUNT(*) FROM received").fetchone()[0]
        assert before == (1 if mode == "before-ack" else 0)
        restarted = subprocess.check_output(
            [*invocation, "recover", str(folder), str(time.clock_gettime(time.CLOCK_MONOTONIC))], text=True, timeout=10
        )
        measured = json.loads(restarted)
        assert len(measured) == 100 and min(measured) >= 0
        latencies.extend(measured)
        attempts += before + len(measured)
        with closing(inventory.connect()) as source, closing(sqlite3.connect(folder / "destination.sqlite3")) as target:
            query = "SELECT sequence, operation_id, kind, detail FROM {} ORDER BY sequence"
            expected = [tuple(row) for row in source.execute(query.format("events"))]
            actual = target.execute(query.format("received")).fetchall()
            assert actual == expected and not deliver(inventory, EvidenceStore(folder / "destination.sqlite3"))
            persisted += len(actual)
    return dict(expected_events=200, recovered_events=persisted, duplicate_rows=0,
                receive_attempts=attempts, p95_seconds=round(sorted(latencies)[math.ceil(.95*len(latencies))-1], 4))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        worker(sys.argv[1], Path(sys.argv[2]))
    else:
        with TemporaryDirectory() as work:
            directory = Path(work)
            print(json.dumps(dict(
                concurrency=concurrent_submissions(directory),
                inventory_contention=competing_operations(directory),
                crash_recovery=recovery(directory),
            ), indent=2))
