"""Regression tests for verification, owner tokens and CLI resumption."""

import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import dashboard, dispatch_guard, plans, run_ledger
from test_dispatch_safety import task


class PlanChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(chdir(self.root))
        self.enterContext(redirect_stdout(StringIO()))
        self.db = run_ledger.RunLedger(self.root / "trial.db")
        self.source = self.root / "input"
        self.source.write_text("source")
        self.hit = []
        self.plan = self.root / "jobs.json"
        self.plan.write_text(json.dumps([task("A"), task("B", "A")]))

    def review(self, key, *args, action="run"):
        def execute(item, run, token):
            self.hit.append(item["id"])
            return True

        return plans.command(
            [action, str(self.plan), "--run", key, *args], self.db, execute
        )

    def test_test_commands_are_explicit_fresh_and_exact(self):
        cmd = "touch project-file"
        self.plan.write_text(json.dumps([task("A") | {"test": cmd}]))
        with self.assertRaises(ValueError):
            self.review("a")
        self.assertFalse(Path("project-file").exists())
        self.assertFalse(self.hit)
        with self.assertRaises(ValueError):
            self.review("b", "--approve-test", "A", "true")
        self.assertFalse(Path("project-file").exists())
        Path("tests.log").write_text("an old passing result")
        for n, (command, status) in enumerate(
            [
                ("false", "failed"),
                ("true", "passed"),
                ("tool-that-does-not-exist-123", "not_run"),
            ]
        ):
            self.plan.write_text(
                json.dumps([task("A") | {"test": command}, task("B", "A")])
            )
            key = "run" + str(n)
            self.hit.clear()
            self.assertEqual(
                self.review(key, "--approve-test", "A", command),
                int(status != "passed"),
            )
            self.assertEqual(self.hit, ["A", "B"] if status == "passed" else ["A"])
            checks = dashboard.rows(self.db, key)["checks"]
            self.assertEqual(
                [x["state"] for x in checks if x["kind"] == "test"], [status]
            )

    def test_resume_rechecks_inputs(self):
        self.assertEqual(self.review("test"), 0)
        self.assertEqual(self.review("test", action="resume"), 0)
        self.assertEqual(self.hit, ["A", "B"])
        self.source.write_text("changed")
        with self.assertRaises(ValueError):
            self.review("test", action="resume")
        self.assertEqual(self.hit, ["A", "B"])

    def test_reconcile_only_same_token_and_no_manual_pass(self):
        from lib.reconciliation import reconcile

        self.plan.write_text(
            json.dumps([task("A") | {"acceptance": ["manual"]}, task("B", "A")])
        )
        self.assertEqual(self.review("test"), 1)
        token = self.db._run_read(
            lambda c: c.execute("SELECT owner FROM plan_jobs WHERE id='A'").fetchone()[
                0
            ]
        )
        with self.assertRaises(ValueError):
            reconcile(self.db, "test", "A", token, "accept")
        reconcile(self.db, "test", "A", token, "retry")
        self.assertEqual(self.review("test", action="resume"), 1)
        with self.assertRaises(ValueError):
            reconcile(self.db, "test", "A", token, "retry")
        self.assertEqual(self.hit, ["A", "A"])

    def test_conflict_preserves_first_result_and_loop_resets(self):
        g = dispatch_guard
        key = (self.db, "run", "task")
        for i in range(3):
            self.assertEqual(g.claim(*key, str(i), "sig"), "")
            g.finish(*key, str(i), "failed", "sig", error_digest="same")
        self.assertEqual(g.claim(*key, "blocked", "sig"), "loop")
        self.assertEqual(g.claim(*key, "ok", "changed"), "")
        g.finish(*key, "ok", "confirmed", output_sha="first")
        with self.assertRaises(ValueError):
            g.finish(*key, "ok", "failed", output_sha="second")
        self.assertEqual(
            self.db._run_read(
                lambda c: tuple(
                    c.execute("SELECT state,repeats FROM dispatch_receipts").fetchone()
                )
            ),
            ("confirmed", 0),
        )
        self.assertEqual(
            self.db._run_read(
                lambda c: tuple(
                    c.execute(
                        "SELECT result,output_sha FROM dispatch_audit WHERE token='ok'"
                    ).fetchone()
                )
            ),
            ("conflict", "first"),
        )

    def test_hidden_files_and_links_are_not_forwarded(self):
        from lib import isolated_check

        os.symlink("input", "linked")
        Path(".env").write_text("test")
        for name in ("linked", ".env", "../file"):
            with self.assertRaises(ValueError):
                isolated_check.command(
                    [
                        "--image",
                        "example",
                        "--file",
                        name,
                        "--dry-run",
                        "--",
                        "cat",
                        name,
                    ]
                )
        self.assertEqual(
            isolated_check.command(
                [
                    "--image",
                    "example",
                    "--file",
                    "input",
                    "--dry-run",
                    "--",
                    "cat",
                    "input",
                ]
            ),
            0,
        )
