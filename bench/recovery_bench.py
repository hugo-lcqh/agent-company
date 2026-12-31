"""Process-level fault injection using a private Git-free fixture and real SQLite, no model calls."""

import json
import multiprocessing
import os
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "company"))
from lib import dispatch_guard, plans, run_ledger


def jobs(*ids):
    return [
        {
            "id": key,
            "role": "qa",
            "goal": "sample",
            "level": "normal",
            "test": "",
            "acceptance": ["file:input non-empty"],
            "files": ["input"],
            "depends_on": ["A"] if key == "B" else [],
        }
        for key in ids
    ]


def crash(root):
    ledger = run_ledger.RunLedger(root / "test.db")

    def record(item):
        with closing(sqlite3.connect(root / "side.db")) as link:
            link.execute("INSERT INTO writes VALUES (?)", (item["id"],))
            link.commit()
        os._exit(42)

    plans.run(ledger, "restart", root, jobs("A", "B", "C"), record, 1)


def dispatch(root, barrier, shared):
    os.environ["CREW_MAX_WORKERS"] = "2"
    ledger = run_ledger.RunLedger(root / "test.db")

    def record(key):
        with dispatch_guard.slot(root) as waited, closing(sqlite3.connect(root / "side.db")) as conn:
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (key, 1, time.monotonic_ns(), waited))
            conn.commit()
            time.sleep(0.14)
            conn.execute("INSERT INTO events VALUES(?,?,?,0)", (key, -1, time.monotonic_ns()))
            conn.commit()
        return "passed"

    barrier.wait(timeout=20)
    if shared:
        plans.run(
            ledger, "shared", root, jobs("P", "Q", "R", "S", "T", "U"), lambda item: record(item["id"]), 3
        )
    else:
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(record, [f"{os.getpid()}-{n}" for n in range(3)]))


def verify(condition, what):
    if not condition:
        raise RuntimeError(what)


def exercise(root):
    ctx = multiprocessing.get_context("spawn")
    ledger = run_ledger.RunLedger(root / "test.db")
    with closing(sqlite3.connect(root / "side.db", isolation_level=None)) as conn:
        conn.execute("CREATE TABLE writes(job TEXT)")
        conn.execute("CREATE TABLE events(job TEXT,delta INTEGER,stamp INTEGER,wait INTEGER)")
        p = ctx.Process(target=crash, args=(root,))
        p.start()
        p.join(30)
        verify(p.exitcode == 42, "crash not reproduced")

        def work(item):
            with closing(sqlite3.connect(root / "side.db", isolation_level=None)) as db:
                db.execute("INSERT INTO writes VALUES (?)", (item["id"],))
            return "passed"

        states = [plans.run(ledger, "restart", root, jobs("A", "B", "C"), work, 2) for _ in range(2)]
        written = [r[0] for r in conn.execute("SELECT * FROM writes")]
        verify(
            written == ["A", "C"] and states == [{"A": "outcome_unknown", "B": "pending", "C": "passed"}] * 2,
            "unsafe recovery",
        )
        out = {"restart_states": states, "writes": written}
        for shared in (False, True):
            barrier = ctx.Barrier(2)
            children = [ctx.Process(target=dispatch, args=(root, barrier, shared)) for _ in range(2)]
            for child in children:
                child.start()
            for child in children:
                child.join(30)
                verify(child.exitcode == 0, "dispatch failed")
            count = peak = 0
            seen = []
            delays = []
            for key, delta, wait in conn.execute("SELECT job,delta,wait FROM events ORDER BY stamp"):
                count += delta
                peak = max(peak, count)
                if delta == 1:
                    seen.append(key)
                    delays.append(wait)
            verify(len(seen) == len(set(seen)) == 6 and peak == 2 and count == 0, "capacity or duplicate claim")
            out["same_plan" if shared else "separate_dispatchers"] = {
                "workers": len(seen),
                "peak": peak,
                "duplicates": len(seen) - len(set(seen)),
                "queue_ms": sorted(delays),
            }
            conn.execute("DELETE FROM events")
        return out


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(exercise(Path(folder).resolve()), indent=2))
