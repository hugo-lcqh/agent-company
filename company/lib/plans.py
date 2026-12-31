"""Durable review and worktree plans. Only run explicitly approved commands."""

import argparse
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import acceptance, dispatch_guard, memory_guard, plan_checks


def preview(tasks):
    groups = acceptance.layers(tasks)
    conflicts = []
    owners = {}
    needs = {}
    index = {t["id"]: t for t in tasks}
    for group in groups:
        for key in group:
            item = index[key]
            deps = set(item["depends_on"])
            needs[key] = deps.union(*(needs[d] for d in deps))
            for filename in set(item["files"]):
                path = Path(filename)
                if not path.parts or path.is_absolute() or ".." in path.parts:
                    raise ValueError("unsafe plan path")
                # A directory and any descendant overlap, even with different literal names.
                for previous in {
                    owner
                    for other, items in owners.items()
                    if path == other or path in other.parents or other in path.parents
                    for owner in items
                }:
                    if previous not in needs[key] and "security_reviewer" not in (
                        item["role"],
                        index[previous]["role"],
                    ):
                        conflicts.append([previous, key, filename])
                owners.setdefault(path, []).append(key)
    return {
        "layers": groups,
        "potential_write_conflicts": conflicts,
        "waits": {t["id"]: t["depends_on"] for t in tasks if t["depends_on"]},
    }


def run(db, name, root, tasks, execute, parallel, *, revision=None):
    preview(tasks)
    key = dispatch_guard.digest(
        json.dumps([str(Path(root).resolve()), tasks, revision], sort_keys=True)
    )

    def init(c):
        c.execute("""CREATE TABLE IF NOT EXISTS plan_jobs(
            name TEXT, id TEXT, digest TEXT, state TEXT, owner TEXT, pid INTEGER, stamp REAL,
            PRIMARY KEY(name,id))""")
        existing = c.execute(
            "SELECT digest FROM plan_jobs WHERE name=? LIMIT 1", (name,)
        ).fetchone()
        if (
            not existing
            and c.execute("SELECT 1 FROM runs WHERE run_id=?", (name,)).fetchone()
        ):
            raise ValueError("run already in use outside this plan")
        if existing and existing[0] != key:
            raise ValueError("plan, declared inputs or project changed; use a new run")
        for item in tasks:
            c.execute(
                "INSERT OR IGNORE INTO plan_jobs VALUES(?,?,?,'pending',NULL,NULL,?)",
                (name, item["id"], key, time.time()),
            )
        for row in c.execute(
            "SELECT id,pid FROM plan_jobs WHERE name=? AND state='running'", (name,)
        ).fetchall():
            try:
                os.kill(row["pid"], 0)
            except ProcessLookupError:
                c.execute(
                    "UPDATE plan_jobs SET state='outcome_unknown' WHERE name=? AND id=?",
                    (name, row["id"]),
                )

    db._run_write(init)

    def status(c):
        return dict(
            c.execute(
                "SELECT id,state FROM plan_jobs WHERE name=? ORDER BY rowid", (name,)
            )
        )

    def work():
        while True:
            token = uuid.uuid4().hex

            def claim(c, token=token):
                states = status(c)
                for item in tasks:
                    if states[item["id"]] == "pending" and all(
                        states[k] == "passed" for k in item["depends_on"]
                    ):
                        c.execute(
                            "UPDATE plan_jobs SET state='running',owner=?,pid=?,stamp=? WHERE name=? AND id=?",
                            (token, os.getpid(), time.time(), name, item["id"]),
                        )
                        return item

            item = db._run_write(claim)
            if item is None:
                return
            state = "outcome_unknown"
            try:
                result = execute(item, token) if revision else execute(item)
                if result in ("passed", "failed", "blocked", "unverified"):
                    state = result
            finally:

                def commit(c, state=state, item=item, token=token):
                    changed = c.execute(
                        """UPDATE plan_jobs SET state=?,stamp=? WHERE name=? AND id=?
                        AND state='running' AND owner=?""",
                        (state, time.time(), name, item["id"], token),
                    ).rowcount
                    if changed != 1:
                        raise ValueError("stale plan result")

                db._run_write(commit)

    with ThreadPoolExecutor(max_workers=parallel) as pool:
        futures = [pool.submit(work) for _ in range(min(len(tasks), parallel))]
        for job in futures:
            job.result()
    return db._run_read(status)


def control(db, name, key, action):
    states = {
        "pause": ("pending", "paused"),
        "resume": ("paused", "pending"),
        "cancel": ("pending", "cancelled"),
    }
    old, new = states[action]

    def apply(c):
        if not c.execute(
            """UPDATE plan_jobs SET state=?,stamp=? WHERE name=? AND id=?
                AND (state=? OR (?='cancel' AND state='paused'))""",
            (new, time.time(), name, key, old, action),
        ).rowcount:
            raise ValueError(
                "invalid task state for action (only queued or paused jobs)"
            )

    db._run_write(apply)


def command(argv, db, execute):
    if argv and argv[0] == "control":
        parser = argparse.ArgumentParser(prog="crew plan control")
        parser.add_argument("run")
        parser.add_argument("task")
        parser.add_argument("action", choices=["pause", "resume", "cancel"])
        args = parser.parse_args(argv[1:])
        control(db, args.run, args.task, args.action)
        return 0
    parser = argparse.ArgumentParser(
        prog="crew plan",
        description="Preview any plan, review by default, opt in to isolated code changes",
    )
    parser.add_argument("action", choices=["preview", "run", "resume"])
    parser.add_argument("file", type=Path)
    parser.add_argument("--run")
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help="isolated Codex coder, requires tests and downstream QA",
    )
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument(
        "--context-file",
        action="append",
        nargs=2,
        default=[],
        metavar=("TASK", "FILE"),
        help="share a declared text file with a specific read-only reviewer",
    )
    parser.add_argument(
        "--approve-test",
        action="append",
        nargs=2,
        metavar=("TASK", "COMMAND"),
        default=[],
        help="dispatcher runs exact, trusted argv locally outside worker sandbox",
    )
    parser.add_argument(
        "--sandbox-test",
        action="append",
        nargs=2,
        metavar=("TASK", "IMAGE"),
        default=[],
        help="use an installed Docker image and only the files declared by this task",
    )
    args = parser.parse_args(argv)
    data = json.loads(
        memory_guard._read_regular_file_bounded(
            args.file.absolute(), max_bytes=512000, errors="strict"
        )
    )
    if (
        isinstance(data, dict)
        and set(data) != {"tasks"}
        and (
            acceptance.problems(data, "architect")
            or data["status"] != "completed"
            or data["requires_decision"]
        )
    ):
        raise ValueError("unapproved or invalid architect handoff")
    tasks = data.get("tasks") if isinstance(data, dict) else data
    if not tasks:
        raise ValueError("empty plan")
    report = preview(tasks)
    if args.action == "preview":
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if (
        not args.run
        or not acceptance.ID.fullmatch(args.run)
        or not 1 <= args.jobs <= 32
    ):
        parser.error("valid --run and --jobs 1..32 required")
    allowed = {"qa", "security_reviewer", "debugger"}
    if args.allow_writes:
        allowed.add("coder")
    if any(t["role"] not in allowed for t in tasks):
        raise ValueError("review plans allow qa, security_reviewer, debugger only")
    approved = plan_checks.approved_commands(tasks, args.approve_test)

    images = dict(args.sandbox_test)
    if len(images) != len(args.sandbox_test) or images.keys() - approved.keys():
        raise ValueError("sandbox requires a unique task and matching --approve-test")
    from . import isolated_check

    for image in images.values():
        isolated_check.validate_image(image)
    policy = "|docker:" + json.dumps(images, sort_keys=True) if images else ""
    contexts = {}
    by_id = {item["id"]: item for item in tasks}
    for task_id, rel in args.context_file:
        target = by_id.get(task_id)
        if not target or target["role"] == "coder" or rel not in target["files"]:
            raise ValueError("context must name a declared file of a read-only task")
        paths = contexts.setdefault(task_id, [])
        if rel in paths or len(paths) >= 5:
            raise ValueError("expected at most five distinct context files per task")
        paths.append(rel)
    if contexts:
        policy += "|context:" + json.dumps(contexts, sort_keys=True)
        from . import retrieval

        original = execute

        def with_sources(item, run, token, **kw):
            if item["id"] in contexts:
                kw["excerpts"] = retrieval.excerpts(
                    kw.get("workspace") or Path.cwd(), contexts[item["id"]]
                )
            return original(item, run, token, **kw)

        execute = with_sources
    if args.action == "resume" and not db._run_read(
        lambda c: (
            c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_jobs'"
            ).fetchone()
            and c.execute(
                "SELECT 1 FROM plan_jobs WHERE name=?", (args.run,)
            ).fetchone()
        )
    ):
        raise ValueError("unknown review plan")

    root = Path.cwd()
    if any(t["role"] == "coder" for t in tasks):
        from . import plan_workspace

        if report["potential_write_conflicts"]:
            raise ValueError("undeclared dependencies for overlapping files")
        for t in tasks:
            if t["role"] == "coder" and (
                not t["files"]
                or not t["acceptance"]
                or t["id"] not in approved
                or not any(
                    r["role"] == "qa" and t["id"] in r["depends_on"] and r["acceptance"]
                    for r in tasks
                )
            ):
                raise ValueError(
                    "each coder needs explicit files, criteria, approved test and dependent QA"
                )
        with plan_workspace.workspace(db, root, args.run, tasks) as (base, run_one):
            states = run(
                db,
                args.run,
                root,
                tasks,
                lambda item, token: run_one(item, token, approved, execute, images),
                1,
                revision="worktree:" + base + policy,
            )
        print(json.dumps(states))
        return 0 if all(x == "passed" for x in states.values()) else 1
    revision = acceptance.revision(root, tasks)

    def review(item, token):
        return plan_checks.check(
            db, args.run, item, token, root, tasks, revision, approved, execute, images
        )

    states = run(
        db,
        args.run,
        root,
        tasks,
        review,
        min(args.jobs, dispatch_guard.capacity()),
        revision=revision + policy,
    )
    if acceptance.revision(root, tasks) != revision:
        raise ValueError("review inputs changed, use a new run")
    print(json.dumps(states))
    return 0 if all(x == "passed" for x in states.values()) else 1
