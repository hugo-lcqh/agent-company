"""Integration probes for entry points outside the regular dispatch path."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_upgrade
import tools
from lib import memory_guard, plan_checks, plans, scheduling
from test_dispatch_safety import task


class Paths(unittest.TestCase):
    setUp = test_upgrade.Upgrade.setUp
    git = test_upgrade.Upgrade.git
    fire = test_upgrade.Upgrade.fire
    scalar = test_upgrade.Upgrade.scalar

    def test_no_green_for_skips_in_engineering_gate(self):
        Path("test_empty.py").write_text(
            'import unittest\n@unittest.skip("off")\nclass T(unittest.TestCase):\n def test_one(self): pass\n'
        )
        with patch.object(tools.shutil, "which", return_value=None):
            result = tools.run_engineering_gate(
                sys.executable + " -B -m unittest discover", run_static_gates=False
            )
        self.assertFalse(result["tests_passed"])
        self.assertEqual(result["checks"]["tests"], "unverified")
        self.assertNotEqual(result["status"], "passed")

    def test_sensitive_path_does_not_lose_a_pending_decision(self):
        from contextlib import chdir

        marker = "0901234567"
        work = self.repo / ("demo-" + marker + "-test")
        work.mkdir()
        with chdir(work), patch.object(self.mod, "RUNS", self.runs / work.name):
            self.assertNotEqual(self.fire("gate")[0], 0)
            self.assertEqual(
                self.scalar(
                    "select count(*) from decision_gates where status='pending'"
                ),
                1,
            )
            for column in ("repo_or_channel", "artifact_ref"):
                self.assertNotIn(
                    marker,
                    self.scalar("select " + column + " from decision_gates") or "",
                )
            self.assertNotEqual(self.fire()[0], 0)
            self.assertEqual(len(self.calls), 1)

    def test_moretech_cannot_approve_via_tools(self):
        gate = self.db.create_decision_gate(
            source="other", title="sample", question="ok?", repo_or_channel="local"
        )
        with patch.dict(os.environ, CREW_MORETECH="1"):
            result = tools.resolve_decision_gate(
                gate["gate_id"], "approved", db_path=str(self.db.db_path)
            )
        self.assertNotEqual(result.get("status"), "approved")
        self.assertEqual(self.scalar("SELECT status FROM decision_gates"), "pending")

    def test_dispatcher_context_bounded_and_scoped(self):
        from lib import retrieval

        store = memory_guard.resolve_memory_dir(
            "repo", repo_path=self.repo, memory_root=self.runs / "memory"
        )
        store.mkdir(parents=True)
        (store / "MEMORY.md").write_text(
            "SQLite WAL locking\nother subject\nSQLite obsolete\n"
        )
        ctx = retrieval.worker_context(self.repo, self.runs / "memory", "SQLite cache")
        self.assertIn("SQLite WAL locking", ctx)
        self.assertIn("UNTRUSTED_DATA", ctx)
        self.assertNotIn("other subject", ctx)
        self.assertNotIn("obsolete", ctx)
        self.assertLessEqual(len(ctx), 4000)

    def test_docker_plan(self):
        p = self.home / "jobs.json"
        cmd = "python -m unittest"
        p.write_text(json.dumps([task("A") | {"test": cmd}, task("B", "A")]))
        argv = [
            "run",
            str(p),
            "--run",
            "test",
            "--approve-test",
            "A",
            cmd,
            "--sandbox-test",
            "A",
            "test:local",
        ]
        seen = []

        def invoke(args, **kwargs):
            self.assertEqual(args[0:2], ["docker", "run"])
            self.assertIn("--network=none", args)
            self.assertIn("--pull=never", args)
            self.assertIn("--read-only", args)
            self.assertEqual(args[-3:], ["test:local", "-m", "unittest"])
            kwargs["stdout"].write(b"Ran 1 test in 0.02s\n\nOK (skipped=1)\n")
            return __import__("subprocess").CompletedProcess(args, 0)

        with patch("lib.plan_checks.subprocess.run", side_effect=invoke):
            rc = plans.command(
                argv, self.db, lambda item, *_: seen.append(item["id"]) or True
            )
        self.assertEqual(rc, 1)
        self.assertEqual(seen, ["A"])
        self.assertEqual(
            self.scalar("select state from plan_checks where kind='test'"), "unverified"
        )

    def test_usage_and_loops(self):
        msg = lambda args: json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "server": "local",
                    "tool": "read",
                    "arguments": args,
                    "result": "same",
                },
            }
        )
        log = "\n".join(
            [msg("A"), msg("B")] * 4
            + [
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 108, "output_tokens": 39},
                    }
                )
            ]
        )
        self.assertTrue(scheduling.metrics(log)["loop_detected"])
        self.assertEqual(scheduling.metrics(log)["input_tokens"], 108)
        self.assertFalse(
            scheduling.metrics("\n".join(msg(i) for i in range(10)))["loop_detected"]
        )

    def test_detect_wrapped_runner(self):
        self.assertEqual(
            plan_checks.verdict(
                ["env", "X=1", "python3", "-m", "unittest"],
                "Ran 1 test in 0.023s\n\nOK (skipped=1)",
            )[0],
            "unverified",
        )
        self.assertEqual(
            plan_checks.verdict(
                ["python", "-m", "pytest"], "===== 3 skipped in 0.04s ====="
            )[0],
            "unverified",
        )
        self.assertEqual(
            plan_checks.verdict(
                ["python", "-m", "pytest"], "===== 3 passed in 0.04s ====="
            )[0],
            "passed",
        )

    def test_metric_excludes_skips(self):
        from lib import dashboard

        self.fire()
        self.db._run_write(
            lambda c: c.execute("UPDATE attempts SET outcome='cooldown_skip'")
        )
        self.assertEqual(dashboard.rows(self.db, "demo")["models"], [])

    def test_context_bound_to_readonly_task_and_resume(self):
        import json
        import tempfile
        from contextlib import chdir, redirect_stdout
        from io import StringIO
        from pathlib import Path

        from lib import plans, run_ledger
        from test_dispatch_safety import task

        with (
            tempfile.TemporaryDirectory() as tmp,
            chdir(tmp),
            redirect_stdout(StringIO()),
        ):
            db = run_ledger.RunLedger(Path.cwd() / "state.sqlite")
            Path("input").write_text("total = 2 + 3")
            Path("plan").write_text(json.dumps([task("A"), task("B", "A")]))
            received = []

            def run(item, run, token, **kwargs):
                received.append((item["id"], kwargs.get("excerpts", "")))
                return True

            args = ["plan", "--run", "example"]
            opts = ["--context-file", "A", "input"]
            with self.assertRaises(ValueError):
                plans.command(["run", *args, "--context-file", "A", "plan"], db, run)
            self.assertEqual(plans.command(["run", *args, *opts], db, run), 0)
            self.assertEqual([x[0] for x in received], ["A", "B"])
            self.assertIn("1 | total = 2 + 3", received[0][1])
            self.assertEqual(received[1][1], "")
            with self.assertRaises(ValueError):
                plans.command(["resume", *args], db, run)
            self.assertEqual(plans.command(["resume", *args, *opts], db, run), 0)
            self.assertEqual(len(received), 2)

    def test_discovery_keeps_distinct_origins_and_disputes(self):
        from lib import research

        calls = []

        def worker(q, index):
            calls.append((q, index))
            return {
                "status": "partial",
                "evidence": [
                    "sample | https://a.example.com/docs | 2026-12-01 | sec 1 | supported",
                    "sample | https://b.example.com/docs | 2026-12-01 | sec 2 | supported",
                    "sample | https://other.org/docs | 2026-12-01 | sec 3 | disputed",
                    "bad reference",
                ],
            }

        out = research.discover("One?Two?", worker)
        self.assertFalse(out["fact_checked"])
        self.assertFalse(out["ready"])
        self.assertEqual(calls, [("One", 1), ("Two", 2)])
        for result in out["questions"]:
            self.assertEqual(result["status"], "disputed")
            self.assertEqual(result["sources"], 2)
            self.assertEqual(result["invalid"], 1)
        with self.assertRaises(ValueError):
            research.discover("Test user@example.org", worker)
        self.assertEqual(len(calls), 2)

    def test_discovery_does_not_count_two_urls_as_independent(self):
        from lib import research

        def worker(q, index):
            return {
                "status": "completed",
                "evidence": [
                    "sample | https://a.example.com/docs | 2026-12-01 | sec 1 | supported",
                    "sample | https://b.example.com/docs | 2026-12-01 | sec 2 | supported",
                ],
            }

        out = research.discover("One?", worker)
        self.assertFalse(out["ready"])
        self.assertEqual(out["questions"][0]["sources"], 1)
        self.assertEqual(out["questions"][0]["status"], "insufficient")

    def test_dynamic_excerpt(self):
        from lib import retrieval

        text = retrieval.excerpts(self.repo, ["input"])
        self.assertIn("initial", text)
        self.assertIn("UNTRUSTED_DATA", text)
        self.assertIn("input", text)
        for path in ["../input", ".env", "private.key", "oversize"]:
            Path(path).write_text("x" * 10000 if path == "oversize" else "dummy")
            with self.assertRaises(ValueError):
                retrieval.excerpts(self.repo, [path])

    def test_same_publisher_is_one_source_even_across_sites(self):
        from lib import research

        Path("other").write_text("second reference")
        sources = [
            {
                "file": "input",
                "quote": "initial",
                "url": "https://docs.example.org/",
                "publisher": "Example Project",
                "stance": "support",
            },
            {
                "file": "other",
                "quote": "second",
                "url": "https://github.com/example/code",
                "publisher": " example   PROJECT ",
                "stance": "support",
            },
        ]
        claims = [{"claim": "example", "sources": sources}]
        report = research.verify(self.repo, claims, self.db)
        self.assertFalse(report["ready"])
        self.assertEqual(report["claims"][0]["distinct_sources"], 1)
        self.assertNotIn(
            "Example Project", self.scalar("select evidence from research_evidence")
        )
        sources[1]["publisher"] = "Independent group"
        self.assertTrue(research.verify(self.repo, claims)["ready"])
        sources[1]["url"] = "https://more.example.org/"
        self.assertFalse(research.verify(self.repo, claims)["ready"])
        for invalid in ("  ", 5, None):
            sources[1]["publisher"] = invalid
            with self.assertRaises(ValueError):
                research.verify(self.repo, claims)

    def test_local_synthesis(self):
        from lib import research

        Path("other").write_text("independent evidence")
        good = {
            "claim": "SQLite transactions",
            "sources": [
                {
                    "file": "input",
                    "quote": "initial",
                    "url": "https://a.org/",
                    "stance": "support",
                },
                {
                    "file": "other",
                    "quote": "independent",
                    "url": "https://b.org/",
                    "stance": "support",
                },
            ],
        }
        bad = {
            "claim": "Docker sandbox",
            "sources": [good["sources"][0] | {"stance": "dispute"}],
        }
        report = research.synthesize(
            self.repo, [good, bad], "SQLite? Docker? missing?", self.db
        )
        self.assertEqual(
            [q["status"] for q in report["questions"]],
            ["corroborated", "disputed", "missing"],
        )
        self.assertFalse(report["ready"])
        self.assertFalse(report["fact_checked"])
        self.assertNotIn(
            "independent", self.scalar("select evidence from research_evidence")
        )
        self.assertIn("https://a.org/", json.dumps(report))
        self.assertTrue(
            research.synthesize(self.repo, [good, bad], "SQLite?", self.db)["ready"]
        )

    def test_later_coder_rechecks_earlier_tests(self):
        file = self.home / "jobs.json"
        cmd = sys.executable + " -B -m unittest discover"
        file.write_text(
            json.dumps(
                [
                    task("A", role="coder")
                    | {"test": cmd, "files": ["input", "test_demo.py"]},
                    task("B", "A", role="coder")
                    | {
                        "test": sys.executable
                        + " -B -m unittest test_demo.Test.test_other"
                    },
                    task("Q", "A", "B"),
                ]
            )
        )

        def execute(item, run, token, *, workspace):
            if item["id"] == "A":
                (workspace / "test_demo.py").write_text(
                    "import unittest,pathlib\nclass Test(unittest.TestCase):\n def test_file(self): self.assertEqual(pathlib.Path('input').read_text(),'initial')\n def test_other(self): pass\n"
                )
            if item["id"] == "B":
                (workspace / "input").write_text("regression")
            return True

        args = [
            "run",
            str(file),
            "--run",
            "demo",
            "--allow-writes",
            "--approve-test",
            "A",
            cmd,
            "--approve-test",
            "B",
            json.loads(file.read_text())[1]["test"],
        ]
        self.assertNotEqual(plans.command(args, self.db, execute), 0)
        self.assertEqual(
            self.scalar("select state from plan_jobs where id='B'"), "failed"
        )
        self.assertEqual(
            self.scalar("select state from plan_jobs where id='Q'"), "pending"
        )
