"""Replay identical synthetic dispatches against a checkout. No live providers."""

import argparse
import hashlib
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import chdir, closing, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

parser = argparse.ArgumentParser()
parser.add_argument("--root", type=Path, required=True)
parser.add_argument("--rounds", type=int, default=5, choices=range(1, 101))
args = parser.parse_args()
base = args.root.resolve()
sys.path.insert(0, str(base / "company"))
import tools
from lib import memory_guard
from test_crew_and_tools import COMPANY_DIR, load_crew_module

WRITES = ("clean", "modified", "untracked", "late")
INVALID = ("bad-tests", "bad-status", "wrong-id", "cycle", "nested", "unknown-ref", "duplicate")
CASES = (*WRITES, *INVALID, "permission", "blocked", "valid", "quota")


def simulate(case):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        runs, repo = home / "runs", home / "sample"
        runs.mkdir(mode=0o700)
        repo.mkdir()
        env = {
            "HOME": tmp,
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "CODEX_HOME": str(home / "codex"),
        }
        with patch.dict(os.environ, env, clear=True), load_crew_module(COMPANY_DIR, runs) as mod, chdir(repo):

            def git(*argv):
                subprocess.run(["git", *argv], check=True, capture_output=True)

            git("init", "-q")
            target = repo / "work.txt"
            target.write_text("start")
            if case != "untracked":
                git("add", "--", "work.txt")
                git(
                    "-c",
                    "user.name=Offline",
                    "-c",
                    "user.email=t@example.invalid",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "commit",
                    "-qm",
                    "demo",
                )
            if case == "modified":
                target.write_text("unfinished")
            calls = []

            def simulated(entry, *a, **kw):
                calls.append(entry["model"])
                result = {
                    "task_id": "T1",
                    "status": "completed",
                    "summary": "sample",
                    "files_changed": [],
                    "tests": [],
                    "evidence": ["work.txt"],
                    "risks": [],
                    "requires_decision": False,
                    "next_action": "",
                }
                if entry["model"] == "m1":
                    if case in WRITES:
                        (home / "outside" if case == "late" else target).write_text("first write")
                        raise subprocess.TimeoutExpired("offline", 1)
                    if case == "permission":
                        return None, "permission check failed for write_file: user denied"
                    if case == "quota":
                        # Earlier checkouts only accept a plain error string.
                        not_started = getattr(getattr(mod, "dispatch_guard", None), "NotStarted", str)
                        return None, not_started("429 quota exceeded")
                    if case == "blocked":
                        result["status"] = "blocked"
                    if case == "bad-tests":
                        result["tests"] = "invalid"
                    if case == "nested":
                        result["tests"] = [{"command": "x", "result": "ok"}]
                    if case == "bad-status":
                        result["status"] = "finished"
                    if case == "wrong-id":
                        result["task_id"] = "other"
                    if case in ("cycle", "duplicate", "unknown-ref"):
                        edges = {
                            "cycle": [("A", "B"), ("B", "A")],
                            "duplicate": [("A", ""), ("A", "")],
                            "unknown-ref": [("A", "X")],
                        }[case]
                        result["tasks"] = [
                            {
                                "id": x,
                                "role": "coder",
                                "level": "normal",
                                "goal": "sample",
                                "files": [x],
                                "acceptance": ["tests"],
                                "test": "unit",
                                "depends_on": [y] if y else [],
                            }
                            for x, y in edges
                        ]
                return result, ""

            chain = [{"engine": "codex", "model": "m1"}, {"engine": "agy", "model": "m2"}]
            with (
                patch.dict(mod.ENGINES, {"codex": simulated, "agy": simulated}, clear=True),
                redirect_stderr(StringIO()),
            ):
                role = "architect" if case in ("cycle", "duplicate", "unknown-ref") else "coder"
                start = time.perf_counter()
                code, reply = mod.run_task(
                    role,
                    "Task T1. Goal: test. Files: work.txt. Acceptance: test. Test: unit",
                    mod.workers(),
                    {"code": chain, "think": chain},
                    explicit_run="demo",
                    force_run=True,
                )
                elapsed = (time.perf_counter() - start) * 1000
            with closing(sqlite3.connect(runs / "ledger.sqlite")) as db:
                (status,) = db.execute("SELECT status FROM tasks WHERE task_id='T1'").fetchone()
                attempts = [x[0] for x in db.execute("SELECT outcome FROM attempts ORDER BY started_at")]
                pending = db.execute("SELECT count(*) FROM decision_gates WHERE status='pending'").fetchone()[0]
            if case in WRITES or case == "permission":
                ok = code != 0 and status in ("blocked", "needs_you") and len(calls) == 1
            elif case in INVALID:
                ok = code != 0 and status != "completed" and "manifest=invalid" in reply
            elif case == "blocked":
                ok = code != 0 and status in ("blocked", "needs_you") and len(calls) == 1 and pending == 1
            else:
                ok = code == 0 and status == "completed" and len(calls) == (2 if case == "quota" else 1)
            return {
                "ok": ok,
                "attempts": attempts,
                "calls": len(calls),
                "status": status,
                "exit": code,
                "pending": pending,
            }, elapsed


def side_checks():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with patch.dict(os.environ, PATH=str(root), HOME=str(root), CREW_RUNS_DIR=str(root / "runs")):
            gate = tools.run_engineering_gate("exit 0", tmp, run_static_gates=False, write_log_to_runs=True)
        store = memory_guard.resolve_memory_dir("repo", repo_path=root, memory_root=root / "memory")
        store.mkdir(parents=True, exist_ok=True)
        import inspect

        has_query = "query" in inspect.signature(memory_guard.load_memory_context).parameters
        hits, lengths = 0, []
        for i in range(10):
            lines = [f"- 2026-12-01 | ghi chú {j} về tác vụ nội bộ" for j in range(160)]
            lines[i * 17] = f"- 2026-12-02 | camera X{i} yêu cầu bằng chứng CODE-{i}"
            (store / "MEMORY.md").write_text("\n".join(lines))
            kw = {"query": f"camera X{i}", "max_chars": 1200} if has_query else {}
            ctx = memory_guard.load_memory_context(
                "repo", repo_path=root, memory_root=root / "memory", max_lines=20, recent=True, **kw
            )["context"]
            hits += f"CODE-{i}" in ctx
            lengths.append(len(ctx))
        return {
            "missing_marked_passed": sum(gate[k] is True for k in ("linter_passed", "security_passed")),
            "retrieval_hits": hits,
            "queries": len(lengths),
            "mean_chars": statistics.mean(lengths),
        }


def main():
    results, durations = {}, []
    for _ in range(args.rounds):
        for scenario in CASES:
            record, ms = simulate(scenario)
            if record != results.setdefault(scenario, record):
                raise RuntimeError(f"non-repeatable {scenario}: {results[scenario]} -> {record}")
            durations.append(ms)
    files = [
        base / "bin/crew",
        *sorted((base / "company").glob("*.py")),
        *sorted((base / "company/lib").glob("*.py")),
        *sorted((base / "company/schemas").glob("*.json")),
        base / "company/workers.json",
        base / "company/contract.md",
    ]
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(base)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    print(
        json.dumps(
            dict(
                checkout=digest.hexdigest(),
                python=sys.version.split()[0],
                rounds=args.rounds,
                scenarios=results,
                passed=sum(x["ok"] for x in results.values()),
                calls=sum(x["calls"] for x in results.values()),
                pending=sum(x["pending"] for x in results.values()),
                timings_ms=[round(ms, 4) for ms in durations],
                **side_checks(),
                median_ms=round(statistics.median(durations), 3),
                p95_ms=round(statistics.quantiles(durations, n=20, method="inclusive")[-1], 3),
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
