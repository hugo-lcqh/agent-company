"""Cross-process capacity, stable dirty-state snapshots and replay protection."""

import contextlib
import fcntl
import hashlib
import os
import stat
import subprocess
import time
from pathlib import Path


def digest(value):
    return hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()


def git_state(cwd, files=None):
    # Git's XY flags are unchanged when a dirty file is edited again.
    argv = [
        "git",
        "--literal-pathspecs",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
    ]
    if files:
        argv += ["--", *files]
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, check=False)
    if proc.returncode:
        return None
    result = hashlib.sha256(proc.stdout)
    paths = [os.fsdecode(line[3:]) for line in proc.stdout.split(b"\0") if line]
    if not paths:
        return ""
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        check=True,
    )
    root = Path(os.fsdecode(top.stdout.rstrip(b"\n")))
    for name in sorted(paths):
        path = root / name
        try:
            st = path.lstat()
        except FileNotFoundError:
            result.update(b"missing")
            continue
        result.update(str((st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino)).encode())
        if stat.S_ISREG(st.st_mode) and st.st_size <= 4 * 1024 * 1024:
            with os.fdopen(
                os.open(path, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK), "rb"
            ) as src:
                result.update(hashlib.file_digest(src, "sha256").digest())
        elif path.is_symlink():
            result.update(os.fsencode(os.readlink(path)))
    return result.hexdigest()


def capacity():
    n = int(os.environ.get("CREW_MAX_WORKERS", "4"))
    if not 1 <= n <= 32:
        raise ValueError("CREW_MAX_WORKERS must be 1..32")
    return n


@contextlib.contextmanager
def slot(runs):
    """Kernel releases reservations on process exit. No PID reuse or stale lease timer."""
    limit = capacity()
    runs.mkdir(mode=0o700, parents=True, exist_ok=True)
    started = time.monotonic()
    while True:
        for i in range(limit):
            fd = os.open(
                runs / f".worker-{i}.lock",
                os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK,
                0o600,
            )
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield int((time.monotonic() - started) * 1000)
                return
            finally:
                os.close(fd)
        if time.monotonic() - started > 1800:
            raise TimeoutError("no worker slot")
        time.sleep(0.05)


def prepare(db):
    def create(c):
        c.execute("""CREATE TABLE IF NOT EXISTS dispatch_receipts(
        run TEXT, task TEXT, token TEXT, state TEXT, pid INTEGER, stamp REAL,
        fingerprint TEXT, repeats INTEGER DEFAULT 0, PRIMARY KEY(run,task))""")
        c.execute("""CREATE TABLE IF NOT EXISTS dispatch_audit(
            token TEXT PRIMARY KEY, run TEXT, task TEXT, result TEXT, recorded REAL,
            queue_ms INTEGER, evidence TEXT, output_sha TEXT, error_digest TEXT)""")

        c.execute("""CREATE TABLE IF NOT EXISTS completed_dispatches(
            run TEXT NOT NULL, task TEXT NOT NULL, fingerprint TEXT NOT NULL, token TEXT NOT NULL,
            PRIMARY KEY(run,task,fingerprint))""")

    db._run_write(create)


class NotStarted(str):
    """Trusted adapter signal, never inferred from arbitrary CLI error text."""


def blocked(c, run, task):
    return c.execute(
        """SELECT status FROM decision_gates WHERE run_id=? AND task_id=?
        AND status IN ('pending','rejected') ORDER BY status DESC LIMIT 1""",
        (run, task),
    ).fetchone()


def claim(db, run, task, token, signature, *, plan_token=None, write=False):
    prepare(db)

    def act(c):
        has_plan = (
            c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_jobs'"
            ).fetchone()
            and c.execute("SELECT 1 FROM plan_jobs WHERE name=?", (run,)).fetchone()
        )
        if (
            has_plan
            and not c.execute(
                "SELECT 1 FROM plan_jobs WHERE name=? AND id=? AND state='running' AND owner=?",
                (run, task, plan_token),
            ).fetchone()
        ):
            return "reserved_plan"
        last = c.execute(
            "SELECT * FROM dispatch_receipts WHERE run=? AND task=?", (run, task)
        ).fetchone()
        gate = blocked(c, run, task)
        if gate and (
            not last or last["state"] not in ("dispatched", "outcome_unknown")
        ):
            return "decision_" + gate[0]
        if last:
            # Also remember the latest success from a pre-upgrade ledger before replacing it.
            if last["state"] == "confirmed" and last["fingerprint"]:
                c.execute(
                    "INSERT OR IGNORE INTO completed_dispatches VALUES(?,?,?,?)",
                    (run, task, last["fingerprint"], last["token"]),
                )
            if (
                write
                and not plan_token
                and c.execute(
                    "SELECT 1 FROM completed_dispatches WHERE run=? AND task=? AND fingerprint=?",
                    (run, task, signature),
                ).fetchone()
            ):
                return "already_completed"
            if last["state"] in ("abort", "accept"):
                return "closed"
            if last["state"] in ("dispatched", "outcome_unknown"):
                return "outcome_unknown"
            if last["repeats"] >= 3 and last["fingerprint"] == signature:
                return "loop"
        c.execute(
            """INSERT INTO dispatch_receipts(run,task,token,state,pid,stamp,fingerprint)
            VALUES(?,?,?,'dispatched',?,?,?) ON CONFLICT(run,task) DO UPDATE SET
            token=excluded.token, state='dispatched', pid=excluded.pid, stamp=excluded.stamp,
            repeats=CASE WHEN fingerprint=excluded.fingerprint THEN repeats ELSE 0 END,
            fingerprint=excluded.fingerprint""",
            (run, task, token, os.getpid(), time.time(), signature),
        )
        return ""

    return db._run_write(act)


def finish(
    db,
    run,
    task,
    token,
    state,
    fingerprint=None,
    *,
    queue_ms=0,
    evidence="unverified",
    output_sha=None,
    error_digest=None,
):
    def act(c):
        previous = c.execute(
            "SELECT error_digest FROM dispatch_audit WHERE run=? AND task=? ORDER BY recorded DESC LIMIT 1",
            (run, task),
        ).fetchone()
        same = bool(previous and previous[0] == error_digest)
        count = c.execute(
            """UPDATE dispatch_receipts SET state=?,stamp=?,
            repeats=CASE WHEN ?='failed' AND fingerprint=? AND ? THEN repeats+1 WHEN ?='failed' THEN 1 ELSE 0 END,
            fingerprint=COALESCE(?,fingerprint)
            WHERE run=? AND task=? AND token=? AND state='dispatched'""",
            (
                state,
                time.time(),
                state,
                fingerprint,
                same,
                state,
                fingerprint,
                run,
                task,
                token,
            ),
        ).rowcount
        c.execute(
            "INSERT OR IGNORE INTO dispatch_audit VALUES(?,?,?,?,?,?,?,?,?)",
            (
                token,
                run,
                task,
                state if count else "stale",
                time.time(),
                queue_ms,
                evidence,
                output_sha,
                error_digest,
            ),
        )
        if count and state == "confirmed" and fingerprint:
            c.execute(
                "INSERT OR IGNORE INTO completed_dispatches VALUES(?,?,?,?)",
                (run, task, fingerprint, token),
            )
        if not count:
            c.execute(
                "UPDATE dispatch_audit SET result='conflict' WHERE token=?", (token,)
            )
        return count

    if not db._run_write(act):
        raise ValueError("stale or duplicate dispatch result")
