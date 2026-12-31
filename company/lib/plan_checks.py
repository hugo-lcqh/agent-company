"""Check dispatcher-approved commands and declared files at review time."""

import shlex
import subprocess
import tempfile
import time

from . import acceptance, dispatch_guard, gate_checks, run_ledger
from .test_results import verdict


def approved_commands(tasks, approvals):
    expected = {
        t["id"]: t["test"]
        for t in tasks
        if t["test"].strip().lower() not in {"", "none", "n/a", "-"}
    }
    allowed = dict(approvals)
    if len(allowed) != len(approvals) or expected != allowed:
        raise ValueError(
            "each required test needs an exact --approve-test TASK COMMAND"
        )
    result = {}
    for key, command in allowed.items():
        args = shlex.split(command)
        if not args or not args[0] or "\0" in command:
            raise ValueError("invalid command")
        result[key] = args
    return result


def _execute(root, argv, *, image=None, files=None):
    # Capture only a bounded, scrubbed excerpt for the private ledger. No shell.
    try:
        with tempfile.TemporaryFile() as output:
            if image:
                from . import isolated_check

                code = isolated_check.run(
                    root,
                    files,
                    image,
                    argv,
                    120,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
            else:
                code = subprocess.run(
                    argv,
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=120,
                    env=gate_checks.build_gate_env(),
                    check=False,
                ).returncode
            size = output.tell()
            output.seek(max(0, size - 131072))
            tail = output.read(131072).decode("utf-8", "replace")
            state, reason = (
                verdict(argv, tail) if code == 0 else ("failed", f"exit {code}")
            )
            output.seek(0)
            snippet = gate_checks.redact_secrets_in_text(
                output.read(4096).decode("utf-8", "replace")
            )
            return (
                state,
                reason,
                run_ledger.sanitize_error_excerpt(snippet),
            )
    except subprocess.TimeoutExpired:
        return "unverified", "timeout", ""
    except OSError as exc:
        return "not_run", type(exc).__name__, ""


def check(
    db,
    name,
    item,
    token,
    root,
    tasks,
    revision,
    approved,
    execute,
    images=None,
    *,
    recheck=(),
):
    checks = []
    key = item["id"]

    def record(kind, content, state, reason, log=""):
        checks.append(
            (
                name,
                key,
                token,
                len(checks),
                revision,
                kind,
                dispatch_guard.digest(content),
                state,
                reason,
                log,
                time.time(),
            )
        )

    def evaluate():
        if acceptance.revision(root, tasks) != revision:
            record("input", revision, "unverified", "input changed")
            return "unverified"
        if not execute(item, name, token):
            record("handoff", key, "blocked", "review incomplete")
            return "blocked"
        if acceptance.revision(root, tasks) != revision:
            record("input", revision, "unverified", "changed during review")
            return "unverified"
        for target in (item, *recheck):
            target_id = target["id"]
            prefix = "" if target_id == key else "recheck " + target_id + " "
            for index, claim in enumerate(target["acceptance"], 1):
                state = acceptance.evaluate(root, [claim])
                record("criterion", claim, state, prefix + f"criterion {index}")
            if target_id in approved:
                image = (images or {}).get(target_id)
                state, reason, log = _execute(
                    root, approved[target_id], image=image, files=target["files"]
                )
                if target["role"] == "coder" and reason == "exit 0 (command only)":
                    state, reason = (
                        "unverified",
                        "coder needs a recognized testing framework",
                    )
                if image:
                    reason = "Docker: " + reason
                record("test", target["test"], state, prefix + reason, log)
        if acceptance.revision(root, tasks) != revision:
            record("input", revision, "unverified", "changed during checks")
            return "unverified"
        states = {r[7] for r in checks}
        if "failed" in states:
            return "failed"
        return "passed" if states == {"passed"} else "unverified"

    def persist(c):
        c.execute("""CREATE TABLE IF NOT EXISTS plan_checks(
            run TEXT,task TEXT,token TEXT,position INTEGER,revision TEXT,kind TEXT,
            claim_sha TEXT,state TEXT,reason TEXT,excerpt TEXT,stamp REAL,
            PRIMARY KEY(token,position))""")
        c.executemany("INSERT INTO plan_checks VALUES(?,?,?,?,?,?,?,?,?,?,?)", checks)

    try:
        status = evaluate()
    except (OSError, ValueError) as exc:
        record("input", revision, "unverified", type(exc).__name__)
        status = "unverified"
    db._run_write(persist)
    return status
