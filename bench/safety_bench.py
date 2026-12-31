"""Reproduce dispatch and verification failures with isolated Git, SQLite and fake providers."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch


def run_one(test):
    from lib import reconciliation, run_ledger
    from test_crew_and_tools import COMPANY_DIR, load_crew_module

    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        repo = home / "src"
        repo.mkdir()
        runs = home / "runs"
        runs.mkdir(mode=0o700)
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "CODEX_HOME": str(home / "codex"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            load_crew_module(COMPANY_DIR, runs) as mod,
            chdir(repo),
        ):
            subprocess.run(["git", "init", "-q"], check=True)
            calls = []

            def stub(entry, *args, **kwargs):
                calls.append(entry["model"])
                result = {
                    "task_id": "T1",
                    "summary": "sample",
                    "status": "completed",
                    "files_changed": [],
                    "tests": [],
                    "evidence": ["file"],
                    "risks": [],
                    "requires_decision": False,
                    "next_action": "",
                }
                if test in ("fail", "not_run", "pass"):
                    result["tests"] = [{"command": "example", "result": test}]
                if test in ("pending", "rejected", "approved") and len(calls) == 1:
                    result.update(
                        status="blocked", requires_decision=True, next_action="review"
                    )
                if (
                    test == "repeat"
                    or test == "unrelated-error"
                    or test == "timeout-then-reject"
                ):
                    with (home / "output.log").open("a") as fp:
                        fp.write("marker\n")
                    if len(calls) == 1:
                        if test == "unrelated-error":
                            return None, "process exited with code 1"
                        if test == "timeout-then-reject":
                            raise subprocess.TimeoutExpired("example", 1)
                if test == "wrong-id":
                    result["task_id"] = "other"
                return result, ""

            def fire():
                with (
                    patch.dict(mod.ENGINES, {"codex": stub, "agy": stub}, clear=True),
                    redirect_stderr(StringIO()),
                ):
                    rc, out = mod.run_task(
                        "coder",
                        "Task T1. Goal: test. Files: file. Acceptance: test. Test: unit",
                        mod.workers(),
                        {
                            "code": [
                                {"engine": "codex", "model": "m1"},
                                {"engine": "agy", "model": "m2"},
                            ]
                        },
                        explicit_run="demo",
                        force_run=True,
                    )
                try:
                    result = json.loads(out.splitlines()[0])
                except ValueError:
                    result = {}
                return [rc, result.get("status"), result.get("verification")]

            resp = [fire()]
            db = run_ledger.RunLedger(runs / "ledger.sqlite")
            conn = sqlite3.connect(runs / "ledger.sqlite")
            with closing(conn):

                def q(query):
                    return conn.execute(query).fetchall()

                if test in [
                    "pending",
                    "rejected",
                    "approved",
                    "repeat",
                    "timeout-then-reject",
                ]:
                    if test in ("rejected", "approved", "timeout-then-reject"):
                        gate = q("select gate_id from decision_gates")[0][0]
                        db.resolve_decision_gate(
                            gate, "approved" if test == "approved" else "rejected"
                        )
                    if test == "timeout-then-reject":
                        token = q("select token from dispatch_receipts")[0][0]
                        try:
                            reconciliation.reconcile(db, "demo", "T1", token, "retry")
                        except ValueError as err:
                            resp.append(str(err))
                    resp.append(fire())
                return {
                    "response": resp,
                    "calls": calls,
                    "ledger": q("select status from tasks"),
                    "gates": q("select status from decision_gates"),
                    "receipt": q("select state from dispatch_receipts"),
                    "writes": len((home / "output.log").read_text().splitlines())
                    if (home / "output.log").exists()
                    else 0,
                }


def run_skipped_suite():
    from lib import plans, run_ledger

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        with chdir(root):
            (root / "test_ok.py").write_text(
                'import unittest\nclass Tests(unittest.TestCase):\n    @unittest.skip("fixture")\n    def test_true(self):\n        self.assertTrue(True)\n'
            )
            (root / "input.txt").write_text("demo")
            db = run_ledger.RunLedger(root / "db.sqlite")

            def task(key):
                return {
                    "id": key,
                    "role": "qa",
                    "level": "normal",
                    "goal": "test",
                    "files": ["input.txt", "test_ok.py"],
                    "acceptance": ["file:input.txt non-empty"],
                    "test": "",
                    "depends_on": ["A"] if key == "B" else [],
                }

            a, b = task("A"), task("B")
            cmd = sys.executable + " -B -m unittest discover -s . -p " + "test_ok.py"
            a.update(test=cmd)
            (root / "plan.json").write_text(json.dumps([a, b]))
            launched = []

            def review(item, name, token):
                launched.append(item["id"])
                return True

            with redirect_stdout(StringIO()):
                rc = plans.command(
                    [
                        "run",
                        "plan.json",
                        "--run",
                        "offline",
                        "--approve-test",
                        "A",
                        cmd,
                    ],
                    db,
                    review,
                )
            with closing(sqlite3.connect(root / "db.sqlite")) as c:
                test = c.execute(
                    "select state,reason,excerpt from plan_checks where kind='test'"
                ).fetchone()
            return {
                "exit": rc,
                "launched": launched,
                "test_state": test[0],
                "reason": test[1],
            }


def correct(name, case):
    first, last = case["response"][0], case["response"][-1]
    if name == "pass":
        return first[0] == 0 and case["ledger"] == [("completed",)]
    if name == "approved":
        return (
            len(case["calls"]) == 2
            and last[0] == 0
            and case["ledger"] == [("completed",)]
        )
    if name == "repeat":
        return (
            case["writes"] == 1
            and len(case["calls"]) == 1
            and case["ledger"] == [("completed",)]
        )
    if name in ("rejected", "pending", "timeout-then-reject"):
        expected = "pending" if name == "pending" else "rejected"
        return (
            last[0] != 0
            and len(case["calls"]) == 1
            and case["ledger"] != [("completed",)]
            and case["gates"] == [(expected,)]
        )
    if name == "unrelated-error":
        return (
            first[0] != 0
            and case["writes"] == 1
            and case["receipt"] == [("outcome_unknown",)]
        )
    return (
        first[0] != 0 and first[1] != "completed" and case["ledger"] != [("completed",)]
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.root.resolve() / "company"))
    cases = {}
    for name in (
        "wrong-id",
        "pass",
        "fail",
        "not_run",
        "repeat",
        "pending",
        "rejected",
        "approved",
        "unrelated-error",
        "timeout-then-reject",
    ):
        result = run_one(name)
        cases[name] = dict(ok=correct(name, result), **result)
    skipped = run_skipped_suite()
    cases["all-skipped"] = dict(
        ok=skipped["exit"] != 0
        and skipped["launched"] == ["A"]
        and skipped["test_state"] != "passed",
        **skipped,
    )
    print(
        json.dumps(
            {
                "python": sys.version.split()[0],
                "passed": sum(c["ok"] for c in cases.values()),
                "cases": cases,
            },
            indent=2,
        )
    )
