"""Behavior of the dispatcher at the CLI / storage boundary."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tools
from lib import memory_guard, run_ledger


def handoff():
    return {
        "task_id": "T1",
        "status": "completed",
        "summary": "x",
        "tests": [],
        "files_changed": [],
        "evidence": ["sample"],
        "risks": [],
        "requires_decision": False,
        "next_action": "",
    }


def task(name, *deps, role="qa"):
    return {
        "id": name,
        "role": role,
        "goal": "review",
        "level": "normal",
        "acceptance": ["file:input non-empty"],
        "test": "",
        "files": ["input"],
        "depends_on": list(deps),
    }


class DispatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = run_ledger.RunLedger(self.root / "ledger.sqlite")
        (self.root / "input").write_text("sample")

    def test_schema_and_cycles(self):
        def valid(**kw):
            return tools.validate_handoff_manifest(json.dumps(handoff() | kw))["valid"]

        self.assertTrue(valid())
        for data in [
            {"tests": "ok"},
            {"status": "finished"},
            {"tests": [{"command": "x", "result": "yes"}]},
            {"files_changed": [None]},
            {"evidence": [{}]},
            {"unexpected": True},
            {"tasks": [task("T1", "T2"), task("T2", "T1")]},
            {"tasks": [task("T1", "T0")]},
            {"tasks": [task("T1"), task("T1")]},
        ]:
            with self.subTest(data=data):
                self.assertFalse(valid(**data))
        self.assertTrue(valid(tasks=[task("T1")]))

    def test_recovery(self):
        from lib import plans

        plan = [task("A"), task("B", "A"), task("C")]
        seen = []

        def worker(item):
            seen.append(item["id"])
            if item["id"] == "A":
                raise SystemExit(42)
            return "passed"

        with self.assertRaises(SystemExit):
            plans.run(self.db, "demo", self.root, plan, worker, 1)
        for _ in range(2):
            result = plans.run(self.db, "demo", self.root, plan, worker, 1)
            self.assertEqual(
                result, {"A": "outcome_unknown", "B": "pending", "C": "passed"}
            )
        self.assertEqual(seen, ["A", "C"])
        with self.assertRaises(ValueError):
            plans.run(self.db, "demo", self.root, [task("X")], worker, 1)

    def test_no_rerun_or_unsafe_dependencies(self):
        from lib import plans

        tasks = [task("A"), task("B", "A")]
        for i, state in enumerate(["passed", "failed", "unverified", "blocked"]):
            calls = []
            for _ in range(2):
                plans.run(
                    self.db,
                    "test" + str(i),
                    self.root,
                    tasks,
                    lambda item, calls=calls, state=state: (
                        calls.append(item["id"]) or state
                    ),
                    2,
                )
            self.assertEqual(calls, ["A", "B"] if state == "passed" else ["A"])

    def test_approval(self):
        from lib import approvals

        data = {
            "action": "draft",
            "channel": "test",
            "account": "demo",
            "target": "shop",
            "version": "a",
            "content": "sample",
        }
        gate = approvals.request(self.db, data, 90)
        self.assertFalse(approvals.consume(self.db, gate, data))
        self.db.resolve_decision_gate(gate, "approved")
        for key in data:
            self.assertFalse(approvals.consume(self.db, gate, data | {key: "changed"}))
        self.assertTrue(approvals.consume(self.db, gate, data))
        self.assertFalse(approvals.consume(self.db, gate, data))
        other = approvals.request(self.db, data, 60)
        self.db.resolve_decision_gate(other, "rejected")
        self.assertFalse(approvals.consume(self.db, other, data))
        last = approvals.request(self.db, data, 60)
        self.db.resolve_decision_gate(last, "approved")
        with patch("time.time", return_value=9e9):
            self.assertFalse(approvals.consume(self.db, last, data))

    def test_qa_skipped(self):
        with patch.dict(os.environ, PATH=str(self.root)):
            out = tools.run_engineering_gate(
                "exit 0", str(self.root), run_static_gates=False
            )
        self.assertIsNone(out["linter_passed"])
        self.assertIsNone(out["security_passed"])
        self.assertEqual(out["checks"]["bandit"], "skipped")
        self.assertEqual(out["checks"]["static"], "not_run")

    def test_rank_and_bound(self):
        store = memory_guard.resolve_memory_dir("repo", self.root, self.root / "memory")
        store.mkdir(parents=True)
        (store / "MEMORY.md").write_text(
            "- Hộp máy chỉ nhận ảnh RAW\n" + "- Xem lại thông tin\n" * 100
        )
        (store / "DECISIONS.md").write_text("- 2026-12-30 | bắt buộc duyệt\n")
        res = memory_guard.load_memory_context(
            "repo",
            self.root,
            self.root / "memory",
            recent=True,
            max_lines=5,
            query="hộp máy",
            max_chars=600,
        )
        self.assertIn("chỉ nhận ảnh RAW", res["context"])
        self.assertIn("bắt buộc duyệt", res["context"])
        self.assertLessEqual(len(res["context"]), 600)
        self.assertIn("selection", res["sources"][0])
        self.assertNotIn(
            "chỉ nhận ảnh RAW",
            memory_guard.load_memory_context(
                "moretech", memory_root=self.root / "memory", query="hộp máy"
            )["context"],
        )

    def test_acceptance(self):
        from lib import acceptance

        check = lambda criteria: acceptance.evaluate(self.root, criteria)
        self.assertEqual(check(["file:input non-empty"]), "passed")
        self.assertEqual(check(["file:input json-valid"]), "failed")
        self.assertEqual(check(["file:../outside exists"]), "unverified")
        self.assertEqual(check(["tests_passed:exit 0"]), "unverified")
        self.assertEqual(check([]), "unverified")
        self.assertEqual(check(["manual review"]), "unverified")

    def test_research(self):
        from lib import research

        report = handoff()
        self.assertFalse(research.assess(report)["ready"])
        report["evidence"] = [
            "price | https://example.org/page | 2026-09-10 | section A | supported"
        ]
        self.assertTrue(research.assess(report)["ready"])
        report["evidence"].append(
            "price | https://example.net/page | 2026-09-10 | section B | disputed"
        )
        self.assertFalse(research.assess(report)["ready"])

    def test_dashboard_escapes_content(self):
        from lib import dashboard

        self.db.ensure_run(
            "demo", kind="engineering", repo_path=str(self.root), title="demo"
        )
        self.db.record_task_start("demo", "T1", "qa", title="<script>alert(1)</script>")
        self.db.record_task_finish("demo", "T1", "blocked", summary="outcome_unknown")
        path = self.root / "view.html"
        self.assertEqual(dashboard.command(["--html", str(path)], self.db), 0)
        self.assertIn("outcome_unknown", path.read_text())
        self.assertNotIn("<script>", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_search_excludes_obsolete_and_no_match_keeps_decisions(self):
        store = memory_guard.resolve_memory_dir("repo", self.root, self.root / "notes")
        store.mkdir(parents=True)
        (store / "DECISIONS.md").write_text("Phải xác nhận trước khi phát hành.\n")
        (store / "MEMORY.md").write_text(
            "- alpha hết hiệu lực\n- beta 2026-11-24\n- beta 2026-01-01\n"
        )

        def lookup(term):
            return memory_guard.load_memory_context(
                "repo", self.root, self.root / "notes", max_lines=1, query=term
            )["context"]

        for term in ("alpha", "missing"):
            self.assertIn("Phải xác nhận", lookup(term))
            self.assertNotIn("beta", lookup(term))
            self.assertNotIn("alpha", lookup(term))
        self.assertIn("2026-11-24", lookup("beta"))

    def test_distinct_binary_versions_invalidate_review(self):
        from lib import acceptance

        path = self.root / "input"
        path.write_bytes(b"\xff")
        before = acceptance.revision(self.root, [task("X")])
        path.write_bytes(b"\xfe")
        self.assertNotEqual(before, acceptance.revision(self.root, [task("X")]))

    def test_approval_exactly_one_consumer(self):
        from concurrent.futures import ThreadPoolExecutor

        from lib import approvals

        data = {
            "action": "draft",
            "channel": "mock",
            "account": "demo",
            "target": "sandbox",
            "version": "1",
            "content": "hello",
        }
        gate = approvals.request(self.db, data, 60)
        self.db.resolve_decision_gate(gate, "approved")
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(
                sum(
                    pool.map(lambda _: approvals.consume(self.db, gate, data), range(8))
                ),
                1,
            )

    def test_conflicting_paths(self):
        from lib import plans

        a = task("A", role="coder") | {"files": ["src"]}
        b = task("B", role="frontend") | {"files": ["src/app.py"]}
        self.assertTrue(plans.preview([a, b])["potential_write_conflicts"])
        self.assertFalse(
            plans.preview([a, b | {"depends_on": ["A"]}])["potential_write_conflicts"]
        )
