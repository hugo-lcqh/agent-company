"""Jarvis report handoffs, local CLI preflight and quota checks without provider calls."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, closing
from pathlib import Path

from test_crew_and_tools import COMPANY_DIR, REPO_DIR, load_crew_module, run_state_env


class WorkerReportsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = root / "project"
        self.cwd.mkdir()
        self.runs = root / "company-runs"
        self.runs.mkdir()
        self.crew = self.enterContext(load_crew_module(COMPANY_DIR, self.runs))
        self.home = root
        self.report = self.runs / "camera" / "rca.md"

    def cli(self, *args):
        environment = {
            **run_state_env(self.runs), "CREW_COMPANY_DIR": str(COMPANY_DIR),
            "HOME": str(self.home), "PATH": "", "CREW_QUOTA_LIMIT": "95",
        }
        return subprocess.run([sys.executable, str(REPO_DIR / "bin/crew"), *args], env=environment,
                              cwd=self.cwd, timeout=10, text=True, capture_output=True, check=False)

    def test_old_brief_stops_before_quota_and_preserves_read_only_spec(self):
        for action in ("Write full RCA report to", "Ghi báo cáo vào", "Lưu RCA tại"):
            with self.subTest(action=action):
                result = self.cli("debugger:hard", f"Task RCA. READ-ONLY. {action} {self.report}.")
                self.assertEqual(result.returncode, 2, result)
                self.assertIn("--report", result.stderr)
        self.assertFalse((self.runs / "ledger.sqlite").exists())
        self.assertFalse(self.report.parent.exists())

    def test_report_preflight_rejects_unsafe_or_ambiguous_destinations(self):
        for args in (["--report", "a.md"], ["--run", "memory", "--report", "x.md"],
                     ["--run", "camera", "--report", "../other.md"],
                     ["--run", "camera", "--report", "/tmp/out.md"],
                     ["--run", "camera", "--report", "x.md", "--report", "y.md"],
                     ["--run", "camera", "--report", "x.md", "coder", "Task B"],
                     ["--run", "camera", "--report", "x.md", "debugger", "Task C"]):
            with self.subTest(args=args):
                result = self.cli(*args, "debugger", "Task A")
                self.assertEqual(result.returncode, 2, result)
        self.report.parent.symlink_to(self.cwd, target_is_directory=True)
        result = self.cli("--report", "rca.md", "--run", "camera", "debugger", "Task A")
        self.assertEqual(result.returncode, 2, result)
        self.assertFalse((self.runs / "ledger.sqlite").exists())
        self.assertFalse((self.cwd / "rca.md").exists())

    def test_report_preflight_skips_depleted_gemini_then_refuses_existing_report(self):
        (self.runs / "agy-usage.json").write_text(json.dumps({"gemini": [0, None]}))
        args = ("--report", "rca.md", "--engine", "agy", "--run", "camera",
                "debugger:hard", f"Task RCA (spec: {self.runs}/camera/spec.md). Investigate playback.")
        result = self.cli(*args)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("gemini còn 0%", result.stdout)
        self.assertFalse(self.report.exists())
        with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as db:
            rows = db.execute("SELECT outcome, pid FROM attempts WHERE run_id='camera'").fetchall()
        self.assertEqual(rows, [("cooldown_skip", None)])
        self.report.write_text("existing")
        result = self.cli(*args)
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("rca.md", result.stderr)
        self.assertEqual(self.report.read_text(), "existing")

    def test_transcript_denial_is_terminal_without_cooldown(self):
        transcript = self.crew.AGY_BRAIN = self.home / "brain"
        logs = transcript / "case1/.system_generated/logs"
        logs.mkdir(parents=True)
        denial = f"user denied permission for write_file({self.report})"
        (logs / "transcript.jsonl").write_text(json.dumps({"status": "ERROR", "content": denial}))
        error = self.crew._agy_last_error("case1")
        self.assertIn(denial, error)
        kind = self.crew.engine_health.parse_cooldown_policy(
            f"agy ended without a manifest (status=SUCCESS); last step error: {error}")
        self.assertEqual(kind, ("permission_denied", 0))
        self.assertEqual(self.crew.engine_health.classify_failure("rate limit"), "quota_exceeded")
        self.assertEqual(self.crew.engine_health.classify_failure("permission to view quota"), "failed")

        # Replay the failure at the engine boundary. Exercise actual fallback, ledger and event handling.
        def denied(entry, prompt, schema, cwd, dirs, timeout, *, readonly):
            self.assertTrue(readonly)
            self.assertEqual(dirs, [])
            self.assertNotIn(str(self.report), prompt)
            self.assertIn(self.crew.worker_reports.REPORT_NOTE, prompt)
            return None, f"agy ended without a manifest (status=SUCCESS); last step error: {error}"

        def unexpected_fallback(*args, **kwargs):
            self.fail("Permission denial must not start a second provider")

        self.crew.ENGINES = {"agy": denied, "codex": unexpected_fallback}
        chain = [{"engine": "agy", "model": "gemini"}, {"engine": "codex", "model": "gpt"}]
        self.report.parent.mkdir()
        with chdir(self.cwd):
            code, output = self.crew.run_task("debugger", "Task RCA-1", self.crew.workers(), {"hard": chain},
                                             level="hard", explicit_run="camera", report=self.report)
        self.assertEqual(code, 1)
        self.assertIn("permission_denied", output)
        self.assertFalse(self.report.exists())
        self.assertFalse(self.crew.COOLDOWNS.exists())
        with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as db:
            self.assertEqual(db.execute("SELECT status FROM tasks").fetchall(), [("blocked",)])
            self.assertEqual(db.execute("SELECT source FROM decision_gates").fetchall(), [("worker_failure",)])
            self.assertIn("permission_denied", db.execute("SELECT error_excerpt FROM attempts").fetchone()[0])
        events = [json.loads(line) for line in (self.runs / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["event"] for e in events], ["start", "fail", "end"])
        self.assertEqual(events[1]["failure_kind"], "permission_denied")

    def test_incomplete_or_untrusted_handoff_cannot_claim_report_path(self):
        self.report.parent.mkdir()
        handoff = {
            "task_id": "RCA-2", "status": "partial", "summary": "Chưa đủ dữ kiện.",
            "files_changed": [], "evidence": ["input.txt"], "tests": [], "risks": [],
            "requires_decision": False, "next_action": "Kiểm tra tiếp", "report_path": "/unverified.md",
        }
        self.crew.ENGINES = {"agy": lambda *args, **kwargs: (handoff, "")}
        for status, decision in (("partial", False), ("completed", True), ("completed", False)):
            handoff.update(status=status, requires_decision=decision)
            with self.subTest(status=status, decision=decision), chdir(self.cwd):
                code, output = self.crew.run_task("debugger", "Task RCA-2", self.crew.workers(),
                                                 self.crew.chains(), explicit_run=f"camera-{status}-{decision}",
                                                 engine_filter="agy", report=self.report)
                compact = json.loads(output.splitlines()[0])
                if status == "completed" and not decision:
                    self.assertEqual(code, 0)
                    self.assertEqual(compact["report_path"], str(self.report))
                    self.assertIn("input.txt", self.report.read_text())
                else:
                    self.assertEqual(code, 1)
                    self.assertNotIn("report_path", compact)
                    self.assertFalse(self.report.exists())

    def test_publish_preserves_details_and_never_replaces_an_existing_report(self):
        manifest = {
            "task_id": "RCA-1", "status": "completed", "summary": "Phân tích lỗi ghi.",
            "files_changed": [], "evidence": ["bin/crew", "company/contract.md"],
            "risks": ["Thiếu file"], "requires_decision": False, "next_action": "Kiểm tra phạm vi",
            "tests": [{"command": "pytest", "result": "not_run"}],
        }
        self.report.parent.mkdir()
        reports = self.crew.worker_reports
        for patch in ({"evidence": None}, {"status": "partial"}, {"status": "blocked"},
                      {"status": "failed"}, {"requires_decision": True}, {"tests": ["pass"]},
                      {"files_changed": ["changed.py"]}, {"summary": ""}, {"task_id": ""},
                      {"evidence": []}, {"evidence": ["  "]}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                reports.publish(self.report, {**manifest, **patch})
            self.assertFalse(self.report.exists())
        reports.publish(self.report, manifest)
        content = self.report.read_text()
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o600)
        for detail in [*manifest["evidence"], *manifest["risks"], manifest["summary"],
                       manifest["next_action"], "not_run", "pytest"]:
            self.assertIn(detail, content)
        with self.assertRaises(ValueError):
            reports.publish(self.report, {**manifest, "summary": "Different"})
        self.assertEqual(self.report.read_text(), content)
        self.assertEqual(list(self.report.parent.iterdir()), [self.report])

    def test_swapped_directory_and_dangling_target_are_rejected(self):
        self.report.parent.mkdir()
        reports = self.crew.worker_reports
        target = reports.destination(self.report.parent, self.report.name)
        self.report.symlink_to(self.cwd / "missing")
        with self.assertRaises(ValueError):
            reports.destination(target.parent, target.name)
        self.report.parent.rename(self.runs / "old")
        self.report.parent.symlink_to(self.cwd, target_is_directory=True)
        with self.assertRaises(ValueError):
            reports.destination(target.parent, target.name)
        self.assertEqual(list(self.cwd.iterdir()), [])
