"""Offline regressions for the dispatcher, with temporary Git and real SQLite."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import (
    approvals,
    dashboard,
    plan_checks,
    plans,
    reconciliation,
    research,
    run_ledger,
)
from test_crew_and_tools import COMPANY_DIR, load_crew_module
from test_dispatch_safety import task


class Upgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.runs = self.home / "runs"
        self.runs.mkdir(mode=0o700)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": tmp.name,
                    "PATH": os.environ["PATH"],
                    "GIT_CONFIG_NOSYSTEM": "1",
                },
                clear=True,
            )
        )
        self.enterContext(chdir(self.repo))
        self.enterContext(redirect_stdout(StringIO()))
        self.mod = self.enterContext(load_crew_module(COMPANY_DIR, self.runs))
        self.git("init", "-q")
        Path("input").write_text("initial")
        self.git("add", "input")
        self.git(
            "-c",
            "user.name=Demo",
            "-c",
            "user.email=local@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "init",
        )
        self.db = run_ledger.RunLedger(self.runs / "ledger.sqlite")
        self.calls = []

    def git(self, *args):
        subprocess.run(["git", *args], capture_output=True, check=True)

    def fire(self, behavior="ok"):
        def stub(entry, *args, **kw):
            self.calls.append(entry["model"])
            m = {
                "task_id": "T1",
                "status": "completed",
                "summary": "summary",
                "files_changed": [],
                "tests": [],
                "evidence": ["input"],
                "risks": [],
                "requires_decision": False,
                "next_action": "",
            }
            if behavior == "gate":
                m.update(status="blocked", requires_decision=True, next_action="review")
            elif behavior == "missing":
                m.update(tests=[{"command": "demo", "result": "not_run"}])
            elif behavior == "failure":
                m.update(tests=[{"command": "demo", "result": "fail"}])
            elif behavior == "timeout":
                raise subprocess.TimeoutExpired("example", 1)
            elif behavior.startswith("write:"):
                with (self.home / "outside").open("a") as log:
                    log.write("x")
                if len(self.calls) == 1:
                    return None, behavior[6:]
            return m, ""

        with patch.dict(self.mod.ENGINES, {"codex": stub, "agy": stub}, clear=True):
            return self.mod.run_task(
                "coder",
                "Task T1. Goal: test. Files: input. Acceptance: test. Test: unit",
                self.mod.workers(),
                {
                    "code": [
                        {"engine": "codex", "model": "one"},
                        {"engine": "agy", "model": "two"},
                    ]
                },
                explicit_run="demo",
            )

    def scalar(self, sql):
        return self.db._run_read(lambda c: c.execute(sql).fetchone()[0])

    def test_decision(self):
        self.fire("gate")
        self.assertNotEqual(self.fire()[0], 0)
        self.db.resolve_decision_gate(
            self.scalar("SELECT gate_id FROM decision_gates"), "rejected"
        )
        self.assertNotEqual(self.fire()[0], 0)
        self.assertEqual(len(self.calls), 1)

    def test_approved_then_duplicate(self):
        self.fire("gate")
        self.db.resolve_decision_gate(
            self.scalar("SELECT gate_id FROM decision_gates"), "approved"
        )
        self.assertEqual(self.fire()[0], 0)
        self.assertNotEqual(self.fire()[0], 0)
        self.assertEqual(len(self.calls), 2)

    def test_reject_recovery(self):
        self.fire("timeout")
        self.db.resolve_decision_gate(
            self.scalar("SELECT gate_id FROM decision_gates"), "rejected"
        )
        for action in ["retry", "accept"]:
            with self.assertRaises(ValueError):
                reconciliation.reconcile(
                    self.db,
                    "demo",
                    "T1",
                    self.scalar("select token from dispatch_receipts"),
                    action,
                )

    def test_ambiguous_write(self):
        self.assertNotEqual(self.fire("write:process exited with code 1")[0], 0)
        self.assertEqual((self.home / "outside").read_text(), "x")
        self.assertEqual(
            self.scalar("select state from dispatch_receipts"), "outcome_unknown"
        )

    def test_ambiguous_quota(self):
        self.assertNotEqual(self.fire("write:429 quota exceeded")[0], 0)
        self.assertEqual((self.home / "outside").read_text(), "x")

    def test_declared_unrun_test_never_confirms_completion(self):
        from lib import dashboard

        rc, out = self.fire("missing")
        self.assertNotEqual(rc, 0)
        result = json.loads(out.splitlines()[0])
        self.assertEqual(
            (result["status"], result["verification"]), ("partial", "unverified")
        )
        data = dashboard.rows(self.db, "demo")
        self.assertNotEqual(data["tasks"][0]["status"], "completed")
        self.assertEqual(data["models"][0]["success_pct"], 0)
        self.assertEqual(data["audit"][0]["worker_evidence"], "unverified")

    def test_gate_created_while_waiting(self):
        from contextlib import contextmanager

        @contextmanager
        def slot(*args):
            self.db.create_decision_gate(
                run_id="demo",
                task_id="T1",
                source="worker_decision",
                title="Confirm",
                question="Check?",
                repo_or_channel="local",
            )
            yield 0

        with patch.object(self.mod.dispatch_guard, "slot", slot):
            self.assertNotEqual(self.fire()[0], 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.scalar("select state from dispatch_receipts"), "blocked")

    def test_replay_across_intervening_request(self):
        from lib import dispatch_guard

        for token, signature in [("t1", "first"), ("t2", "second")]:
            self.assertFalse(
                dispatch_guard.claim(
                    self.db, "demo", "T1", token, signature, write=True
                )
            )
            dispatch_guard.finish(self.db, "demo", "T1", token, "confirmed", signature)
        self.assertEqual(
            dispatch_guard.claim(self.db, "demo", "T1", "t3", "first", write=True),
            "already_completed",
        )

    def test_outcome(self):
        rc, out = self.fire("failure")
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(out.splitlines()[0])["status"], "failed")
        self.assertEqual(self.scalar("select status from tasks"), "failed")
        self.assertEqual(self.scalar("select outcome from attempts"), "failed")
        self.assertEqual(self.scalar("select state from dispatch_receipts"), "failed")

    def test_skips(self):
        for dec in ["@unittest.skip('skip')", "@unittest.expectedFailure", ""]:
            Path("test_example.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    "
                + dec
                + "\n    def test_run(self): self.assertTrue("
                + str(not dec)
                + ")\n"
            )
            state, _, _ = plan_checks._execute(
                self.repo, [sys.executable, "-B", "-m", "unittest", "discover"]
            )
            self.assertEqual(state, "unverified" if dec else "passed")

    def test_verdicts(self):
        for runner, log, expected in [
            ("pytest", "2 skipped in 0.02s", "unverified"),
            ("pytest", "1 passed, 1 skipped in 1.03s", "passed"),
            ("pytest", "1 failed, 2 passed in 1s", "failed"),
            ("pytest", "OK", "unverified"),
            ("unittest", "Ran 0 tests in 0.3s\n\nOK", "unverified"),
            ("go", "? demo [no test files]", "unverified"),
            ("cargo", "test result: ok. 1 passed; 0 failed", "passed"),
        ]:
            self.assertEqual(
                plan_checks.verdict([runner, "test"], log)[0], expected, log
            )

    def test_controls(self):
        p = self.home / "jobs.json"
        p.write_text(json.dumps([task("A"), task("B", "A")]))

        def check(item, *args):
            plans.control(self.db, "test", "B", "pause")
            return True

        self.assertEqual(
            plans.command(["run", str(p), "--run", "test"], self.db, check), 1
        )
        self.assertEqual(
            self.scalar("select state from plan_jobs where id='B'"), "paused"
        )
        plans.control(self.db, "test", "B", "resume")
        plans.control(self.db, "test", "B", "cancel")
        self.assertEqual(
            self.scalar("select state from plan_jobs where id='B'"), "cancelled"
        )

    def test_worktree(self):
        file = self.home / "jobs.json"
        cmd = sys.executable + " -B -m unittest discover"
        file.write_text(
            json.dumps(
                [
                    task("A", role="coder")
                    | {"test": cmd, "files": ["input", "test_demo.py"]},
                    task("B", "A"),
                ]
            )
        )
        seen = []

        def execute(item, run, token, *, workspace):
            self.assertNotEqual(workspace, self.repo)
            seen.append(item["id"])
            if item["id"] == "A":
                (workspace / "input").write_text("updated")
                (workspace / "test_demo.py").write_text(
                    "import unittest,pathlib\nclass Test(unittest.TestCase):\n def test_file(self): self.assertEqual(pathlib.Path('input').read_text(),'updated')\n"
                )
            self.assertEqual((workspace / "input").read_text(), "updated")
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
        ]
        self.assertEqual(plans.command(args, self.db, execute), 0)
        self.assertEqual(Path("input").read_text(), "initial")
        self.assertEqual(seen, ["A", "B"])
        self.assertEqual(plans.command(["resume", *args[1:]], self.db, execute), 0)
        self.assertEqual(seen, ["A", "B"])

    def test_evidence(self):
        claim = {
            "claim": "one",
            "sources": [
                {
                    "file": "input",
                    "quote": "initial",
                    "url": "https://a.example.org/info",
                    "stance": "support",
                }
            ],
        }
        report = research.verify(self.repo, [claim])
        self.assertFalse(report["ready"])
        claim["sources"].append(
            {
                "file": "input",
                "quote": "invented",
                "url": "https://b.org/report",
                "stance": "support",
            }
        )
        self.assertFalse(research.verify(self.repo, [claim])["ready"])
        Path("other").write_text("independent source")
        claim["sources"][1].update(file="other", quote="independent")
        self.assertTrue(research.verify(self.repo, [claim])["ready"])
        claim["sources"][1]["stance"] = "dispute"
        self.assertFalse(research.verify(self.repo, [claim])["ready"])

    def test_loop(self):
        from lib import scheduling

        self.assertTrue(scheduling.loop_detected([("read", "input", "same")] * 4))
        self.assertFalse(
            scheduling.loop_detected([("read", "input", str(i)) for i in range(6)])
        )

    def test_telemetry(self):
        from lib import scheduling

        self.fire()
        scheduling.record(
            self.db,
            self.scalar("select attempt_id from attempts"),
            {"input_tokens": 3, "output_tokens": 2, "cost_usd": 0.01},
        )
        row = dashboard.rows(self.db, "demo")["models"][0]
        self.assertEqual(row["tokens"], 5)
        self.assertEqual(row["cost_usd"], 0.01)

    def test_concurrent_approval_request_has_one_gate(self):
        from concurrent.futures import ThreadPoolExecutor

        payload = {
            "action": "test",
            "channel": "local",
            "account": "one",
            "target": "sample",
            "version": "1",
            "content": "test",
        }
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(
                pool.map(lambda _: approvals.request(self.db, payload, 60), range(8))
            )
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM decision_gates"), 1)
        self.db.resolve_decision_gate(ids[0], "approved")
        self.assertEqual(approvals.request(self.db, payload, 60), ids[0])
        self.assertTrue(approvals.consume(self.db, ids[0], payload))
        self.assertFalse(approvals.consume(self.db, ids[0], payload))

    def test_repeat_approval_request_does_not_extend_or_reuse(self):
        payload = {
            "action": "test",
            "channel": "local",
            "account": "one",
            "target": "sample",
            "version": "1",
            "content": "test",
        }
        with patch("time.time", return_value=1700000000):
            first = approvals.request(self.db, payload, 20)
            again = approvals.request(self.db, payload, 60)
            self.assertEqual(first, again)
            self.assertEqual(self.scalar("SELECT expires FROM approvals"), 1700000020)
        with patch("time.time", return_value=1700000021):
            second = approvals.request(self.db, payload, 30)
            self.assertNotEqual(first, second)
            self.db.resolve_decision_gate(second, "approved")
            self.assertTrue(approvals.consume(self.db, second, payload))
            self.assertFalse(approvals.consume(self.db, second, payload))

    def test_postiz_before_delivery(self):
        import tools
        from test_tools_ledger_mcp import _FakeHTTPResponse

        sent = []

        def fake(req, timeout):
            if req.get_method() == "GET":
                return _FakeHTTPResponse(
                    [{"id": "ig", "providerIdentifier": "instagram"}]
                )
            sent.append(json.loads(req.data))
            return _FakeHTTPResponse([{"postId": "demo"}], status=201)

        with (
            patch.dict(
                os.environ,
                POSTIZ_API_URL="https://example.invalid",
                POSTIZ_API_KEY="stub",
                CREW_LEDGER_DB=str(self.db.db_path),
            ),
            patch.dict(sys.modules, httpx=None),
            patch.object(tools, "_postiz_urlopen", fake),
        ):

            def post(content="sample", **kwargs):
                return tools.publish_to_postiz(
                    "ig",
                    content,
                    "2027-03-01T08:00:00Z",
                    post_type="schedule",
                    **kwargs,
                )

            preview = post()
            self.assertFalse(sent)
            gate = approvals.request(self.db, preview["approval_payload"], 300)
            self.assertNotEqual(post(approval_gate=gate)["status"], "success")
            self.db.resolve_decision_gate(gate, "approved")
            self.assertNotEqual(
                post("changed", approval_gate=gate)["status"], "success"
            )
            self.assertEqual(sent, [])
            self.assertEqual(post(approval_gate=gate)["status"], "success")
            self.assertNotEqual(post(approval_gate=gate)["status"], "success")
            self.assertEqual(len(sent), 1)
            self.assertEqual(
                json.loads(preview["approval_payload"]["content"]), sent[0]
            )

    def test_postiz_snapshot(self):
        import tools
        from test_tools_ledger_mcp import _FakeHTTPResponse

        sent = []
        path = Path("demo.png")
        path.write_bytes(b"first")

        def fake(req, timeout):
            path.write_bytes(b"changed in transit")
            sent.append(b"".join(req.data))
            return _FakeHTTPResponse({"id": "img", "path": "/demo.png"})

        with (
            patch.dict(
                os.environ,
                POSTIZ_API_URL="https://example.invalid",
                POSTIZ_API_KEY="stub",
                CREW_LEDGER_DB=str(self.db.db_path),
                POSTIZ_MEDIA_CACHE=str(self.home / "media.json"),
            ),
            patch.object(tools, "_postiz_urlopen", fake),
        ):
            preview = tools.upload_postiz_asset(str(path))
            self.assertFalse(sent)
            gate = approvals.request(self.db, preview["approval_payload"], 300)
            self.db.resolve_decision_gate(gate, "approved")
            path.write_bytes(b"second")
            self.assertNotEqual(
                tools.upload_postiz_asset(str(path), approval_gate=gate)["status"],
                "success",
            )
            self.assertFalse(sent)
            path.write_bytes(b"first")
            self.assertEqual(
                tools.upload_postiz_asset(str(path), approval_gate=gate)["status"],
                "success",
            )
            self.assertIn(b"first", sent[0])
            self.assertNotIn(b"changed in transit", sent[0])
