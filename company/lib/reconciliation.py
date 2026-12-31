"""Only a dispatcher can reopen an ambiguous attempt."""

import os
import time


def reconcile(db, run, task, token, decision):
    from .dispatch_guard import prepare

    prepare(db)
    if decision not in ("retry", "accept", "abort"):
        raise ValueError("invalid decision")

    def act(c):
        row = c.execute(
            "SELECT * FROM dispatch_receipts WHERE run=? AND task=? AND token=?",
            (run, task, token),
        ).fetchone()
        is_plan = (
            c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_jobs'"
            ).fetchone()
            and c.execute(
                "SELECT state FROM plan_jobs WHERE name=? AND id=? AND owner=?",
                (run, task, token),
            ).fetchone()
        )
        if (
            not is_plan
            and c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_jobs'"
            ).fetchone()
            and c.execute("SELECT 1 FROM plan_jobs WHERE name=?", (run,)).fetchone()
        ):
            raise ValueError("stale plan token")
        if (
            decision != "abort"
            and c.execute(
                """SELECT 1 FROM decision_gates
                WHERE run_id=? AND task_id=? AND (status='rejected' OR
                (status='pending' AND NOT ((source='worker_failure' AND title LIKE 'outcome_unknown:%')
                OR (source='code_diff' AND title LIKE 'Dirty scope on %'))))""",
                (run, task),
            ).fetchone()
        ):
            raise ValueError("pending or rejected decision prevents replay")
        if is_plan:
            if decision == "accept":
                raise ValueError(
                    "review dependencies require verified criteria; retry or abort"
                )
            if is_plan[0] not in {"outcome_unknown", "failed", "blocked", "unverified"}:
                raise ValueError("plan job is not awaiting reconciliation")
            if (
                c.execute(
                    "SELECT 1 FROM decision_gates WHERE run_id=? AND task_id=? AND status IN ('pending','rejected')",
                    (run, task),
                ).fetchone()
                and decision == "retry"
            ):
                raise ValueError(
                    "resolve pending decisions or start a new review after rejection"
                )
            if not row:
                c.execute(
                    "UPDATE plan_jobs SET state=?, stamp=? WHERE name=? AND id=? AND owner=?",
                    (
                        "pending" if decision == "retry" else "aborted",
                        time.time(),
                        run,
                        task,
                        token,
                    ),
                )
                return
        if (
            not row
            or row["state"] in ("abort", "accept", "retry")
            or (
                not is_plan
                and row["state"] not in ("outcome_unknown", "dispatched", "failed")
            )
        ):
            raise ValueError("nothing to reconcile for this token")
        if row["state"] == "dispatched":
            try:
                os.kill(row["pid"], 0)
            except ProcessLookupError:
                pass
            else:
                raise ValueError("dispatcher still running")
        c.execute(
            "UPDATE dispatch_receipts SET state=?,repeats=0,stamp=? WHERE run=? AND task=? AND token=?",
            (decision, time.time(), run, task, token),
        )
        if c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_jobs'"
        ).fetchone():
            c.execute(
                """UPDATE plan_jobs SET state=?,stamp=? WHERE name=? AND id=?
            AND owner=? AND state IN ('outcome_unknown','blocked','failed','unverified')""",
                (
                    {"retry": "pending", "accept": "passed", "abort": "aborted"}[
                        decision
                    ],
                    time.time(),
                    run,
                    task,
                    token,
                ),
            )
        c.execute(
            "UPDATE attempts SET outcome='failed',finished_at=?,error_excerpt=? WHERE run_id=? AND task_id=? AND outcome='running'",
            (time.time(), "manual " + decision, run, task),
        )
        c.execute(
            "UPDATE tasks SET status=?,updated_at=?,summary=? WHERE run_id=? AND task_id=?",
            (
                {"retry": "pending", "accept": "completed", "abort": "blocked"}[
                    decision
                ],
                time.time(),
                "manual " + decision,
                run,
                task,
            ),
        )

        c.execute(
            """UPDATE decision_gates SET status='resolved', resolution=?,resolved_at=?,resolved_by='dispatcher'
             WHERE run_id=? AND task_id=? AND status='pending' AND source IN ('worker_failure','code_diff')
             AND (title LIKE 'outcome_unknown:%' OR title LIKE 'Dirty scope on %')""",
            (decision, time.time(), run, task),
        )
        db._recompute_run_status_in_tx(c, run, time.time())

    db._run_write(act)
