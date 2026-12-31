"""One detached Git worktree per write plan. Serial checks, no automatic integration."""

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import acceptance, dispatch_guard, plan_checks


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull
    )
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            *args,
        ],
        check=False,
        env=env,
        capture_output=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        raise ValueError("Git worktree operation failed: " + args[0])
    return os.fsdecode(result.stdout)


def snapshot(path):
    if Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve() != path:
        raise ValueError("expected worktree root")
    if git(path, "diff", "--cached", "--name-only", "-z"):
        raise ValueError("staged changes require manual review")
    files = {}
    for args in [
        ("diff", "--no-renames", "--name-only", "-z"),
        ("ls-files", "--others", "-z"),
    ]:
        for rel in git(path, *args).split("\0"):
            if not rel:
                continue
            p = acceptance.safe_path(path, rel)
            if (
                len(files) >= 512
                or p.exists()
                and (not p.is_file() or p.stat().st_nlink != 1)
            ):
                raise ValueError("unsafe or excessive worktree changes")
            files[rel] = [
                acceptance.revision(path, [{"files": [rel], "acceptance": []}]),
                p.stat().st_mode if p.exists() else None,
            ]
    return files


@contextmanager
def workspace(db, root, name, tasks):
    if Path(git(root, "rev-parse", "--show-toplevel").strip()).resolve() != root:
        raise ValueError("run write plan at repository root")
    base = git(root, "rev-parse", "--verify", "HEAD").strip()
    if git(root, "status", "--porcelain", "-z", "--untracked-files=all"):
        raise ValueError("write plan needs a clean repo at HEAD")
    parent = Path(db.db_path).resolve().parent / "plan-worktrees"
    if parent.is_relative_to(root):
        raise ValueError("place CREW_RUNS_DIR outside the source repo")
    parent.mkdir(exist_ok=True, mode=0o700)
    if parent.is_symlink() or parent.stat().st_mode & 0o077:
        raise ValueError("unsafe plan directory")
    path = parent / dispatch_guard.digest(name)[:32]
    lock = path.with_suffix(".lock")
    with os.fdopen(
        os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+"
    ) as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def init(c):
            c.execute(
                """CREATE TABLE IF NOT EXISTS plan_workspace(name TEXT PRIMARY KEY,src TEXT,base TEXT,version TEXT)"""
            )
            return c.execute(
                "SELECT src,base,version FROM plan_workspace WHERE name=?", (name,)
            ).fetchone()

        previous = db._run_write(init)

        def version():
            if (
                path.is_symlink()
                or not path.is_dir()
                or git(path, "rev-parse", "HEAD").strip() != base
            ):
                raise ValueError("worktree changed")
            return snapshot(path)

        def fingerprint(files):
            import json

            return dispatch_guard.digest(json.dumps(files, sort_keys=True))

        if previous:
            if tuple(previous) != (str(root), base, fingerprint(version())):
                raise ValueError(
                    "project or worktree changed since checks, inspect before restart"
                )
        else:
            if os.path.lexists(path):
                raise ValueError("worktree exists without receipt")
            git(root, "worktree", "add", "--detach", str(path), base)
            if version():
                raise ValueError("worktree must start clean")
            db._run_write(
                lambda c: c.execute(
                    "INSERT INTO plan_workspace VALUES(?,?,?,?)",
                    (name, str(root), base, fingerprint({})),
                )
            )
        print("Worktree:", path)

        def run_one(item, token, approved, execute, images):
            before = version()
            if db._run_read(
                lambda c: c.execute(
                    "SELECT version FROM plan_workspace WHERE name=?", (name,)
                ).fetchone()[0]
            ) != fingerprint(before):
                return "unverified"
            if not execute(item, name, token, workspace=path):
                return "blocked"
            after = version()
            changed = {
                k for k in set(before) | set(after) if before.get(k) != after.get(k)
            }
            if item["role"] == "coder":
                if not changed or changed - set(item["files"]):
                    return "blocked"
            elif changed:
                return "blocked"
            revision = acceptance.revision(path, tasks)
            previous_checks = []
            if item["role"] == "coder":
                done = db._run_read(
                    lambda c: {
                        row[0]
                        for row in c.execute(
                            "SELECT id FROM plan_jobs WHERE name=? AND state='passed'",
                            (name,),
                        )
                    }
                )
                previous_checks = [t for t in tasks if t["id"] in done]
            state = plan_checks.check(
                db,
                name,
                item,
                token,
                path,
                tasks,
                revision,
                approved,
                lambda *args: True,
                images,
                recheck=previous_checks,
            )
            if version() != after:
                return "unverified"
            if state == "passed":
                db._run_write(
                    lambda c: c.execute(
                        "UPDATE plan_workspace SET version=? WHERE name=?",
                        (fingerprint(after), name),
                    )
                )
            return state

        yield base, run_one
        if git(root, "rev-parse", "HEAD").strip() != base or git(
            root, "status", "--porcelain", "-z"
        ):
            raise ValueError("project changed during plan")
