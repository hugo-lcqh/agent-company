"""Owner-reviewed, content-bound local receipts. Does not publish or send."""

import argparse
import hashlib
import json
import math
import time
from pathlib import Path

from .memory_guard import _read_regular_file_bounded


def binding(data):
    if not isinstance(data, dict) or set(data) != {
        "action",
        "channel",
        "account",
        "target",
        "version",
        "content",
    }:
        raise ValueError(
            "expected action, channel, account, target, version and content"
        )
    if not all(isinstance(v, str) and v.strip() for v in data.values()):
        raise ValueError("approval requires nonempty strings")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def request(db, data, ttl):
    if not 1 <= ttl <= 86400:
        raise ValueError("ttl must be 1..86400 seconds")
    key = binding(data)

    def bind(conn):
        now = time.time()
        conn.execute("""CREATE TABLE IF NOT EXISTS approvals(
            gate_id TEXT PRIMARY KEY REFERENCES decision_gates(gate_id), fingerprint TEXT,
            expires REAL, consumed REAL)""")
        # Serialize duplicate requests and never extend an existing approval window.
        rows = conn.execute(
            """SELECT a.gate_id, a.expires, g.status FROM approvals a
               JOIN decision_gates g ON g.gate_id = a.gate_id
               WHERE a.fingerprint=? AND a.consumed IS NULL
                 AND g.status IN ('pending','approved')""",
            (key,),
        ).fetchall()
        for gate_id, expires, status in rows:
            if expires > now:
                return gate_id
            if status == "pending":
                conn.execute(
                    "UPDATE decision_gates SET status='expired', resolved_at=? WHERE gate_id=?",
                    (now, gate_id),
                )
        gate = db.create_decision_gate(
            source="worker_decision",
            title="Review " + key[:16],
            question="Review exact payload before approving. SHA256 " + key,
            artifact_ref=key,
            repo_or_channel="local",
            options=["approved", "rejected"],
            _connection=conn,
        )
        conn.execute(
            "INSERT INTO approvals VALUES(?,?,?,NULL)",
            (gate["gate_id"], key, now + ttl),
        )
        return gate["gate_id"]

    return db._run_write(bind)


def consume(db, gate, data):
    key = binding(data)

    def take(conn):
        now = time.time()
        return (
            conn.execute(
                """UPDATE approvals SET consumed=? WHERE gate_id=? AND consumed IS NULL
            AND expires>? AND fingerprint=? AND EXISTS (SELECT 1 FROM decision_gates
            WHERE gate_id=? AND status='approved' AND artifact_ref=?)""",
                (now, gate, now, key, gate, key),
            ).rowcount
            == 1
        )

    return db._run_write(take)


def command(argv, db):
    parser = argparse.ArgumentParser(prog="crew approval")
    parser.add_argument("action", choices=["request", "review", "consume"])
    parser.add_argument("file", type=Path)
    parser.add_argument("--gate")
    parser.add_argument("--ttl", type=int, default=1800)
    args = parser.parse_args(argv)
    data = json.loads(
        _read_regular_file_bounded(
            args.file.absolute(), max_bytes=200000, errors="strict"
        )
    )
    if args.action == "request":
        gate_id = request(db, data, args.ttl)
        expires = db._run_read(
            lambda c: c.execute(
                "SELECT expires FROM approvals WHERE gate_id=?", (gate_id,)
            ).fetchone()[0]
        )
        print(
            json.dumps(
                {
                    "gate_id": gate_id,
                    "sha256": binding(data),
                    "ttl": max(0, math.ceil(expires - time.time())),
                }
            )
        )
        return 0
    if not args.gate:
        parser.error("--gate required")
    if args.action == "review":
        row = db._run_read(
            lambda c: c.execute(
                "SELECT * FROM approvals WHERE gate_id=?", (args.gate,)
            ).fetchone()
        )
        if (
            not row
            or row["fingerprint"] != binding(data)
            or row["expires"] <= time.time()
            or row["consumed"]
        ):
            raise ValueError("mismatch, expired or used")
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    ok = consume(db, args.gate, data)
    print(json.dumps({"consumed": ok}))
    return 0 if ok else 1
