"""Unit and concurrency tests for company/lib/run_ledger.py.

Run with either:
  python3 -B -m unittest company/test_run_ledger.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_run_ledger.py
"""

from __future__ import annotations

import hashlib
import inspect
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

from lib import run_ledger  # noqa: E402


class RunLedgerTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.db_path = self.tmp / "runs" / "ledger.sqlite"
        self.enterContext(mock.patch.dict(os.environ, {
            "CREW_RUNS_DIR": str(self.db_path.parent),
            "CREW_LEDGER_DB": str(self.db_path),
            "CREW_TRUSTED_HOOKS_PATH": str(self.db_path.parent / "trusted_hooks.json"),
        }))

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    # --- 1. Path resolution, permissions, symlink safety, PRAGMAs & schema ---

    def test_resolve_ledger_db_path_priority(self) -> None:
        explicit = self.tmp / "explicit.sqlite"
        env_db = self.tmp / "from_env.sqlite"
        env_runs = self.tmp / "from_runs"

        with mock.patch.dict(
            os.environ,
            {
                "CREW_LEDGER_DB": str(env_db),
                "CREW_RUNS_DIR": str(env_runs),
            },
            clear=False,
        ):
            self.assertEqual(run_ledger.resolve_ledger_db_path(explicit), explicit)
            self.assertEqual(run_ledger.resolve_ledger_db_path(None), env_db)

        with mock.patch.dict(
            os.environ,
            {
                "CREW_LEDGER_DB": "",
                "CREW_RUNS_DIR": str(env_runs),
            },
            clear=False,
        ):
            self.assertEqual(
                run_ledger.resolve_ledger_db_path(None),
                env_runs / "ledger.sqlite",
            )

        with mock.patch.dict(
            os.environ,
            {
                "CREW_LEDGER_DB": "",
                "CREW_RUNS_DIR": "",
            },
            clear=False,
        ):
            self.assertEqual(
                run_ledger.resolve_ledger_db_path(None),
                Path("~/.cache/company-runs").expanduser() / "ledger.sqlite",
            )

        with self.assertRaises(ValueError):
            run_ledger.resolve_ledger_db_path("bad\x00path.sqlite")

    def test_permissions_pragmas_and_schema(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)

        parent_mode = stat.S_IMODE(os.lstat(self.db_path.parent).st_mode)
        file_mode = stat.S_IMODE(os.lstat(self.db_path).st_mode)
        self.assertEqual(parent_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        # Verify PRAGMAs on an opened ledger connection
        conn = ledger._open_connection()
        try:
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            synchronous = int(conn.execute("PRAGMA synchronous;").fetchone()[0])

            self.assertEqual(str(journal_mode).lower(), "wal")
            self.assertEqual(user_version, run_ledger.CURRENT_SCHEMA_VERSION)
            self.assertEqual(foreign_keys, 1)
            self.assertEqual(busy_timeout, 5000)
            self.assertEqual(synchronous, 1)  # NORMAL

            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertTrue({"runs", "tasks", "attempts", "decision_gates"}.issubset(tables))

            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
            self.assertTrue(
                {
                    "idx_attempts_engine_started",
                    "idx_tasks_status",
                    "idx_gates_status",
                }.issubset(indexes)
            )

            expected_columns = {
                "runs": {
                    "run_id",
                    "kind",
                    "repo_path",
                    "title",
                    "spec_path",
                    "status",
                    "created_at",
                    "updated_at",
                    "completed_at",
                },
                "tasks": {
                    "run_id",
                    "task_id",
                    "role",
                    "title",
                    "worktree_path",
                    "status",
                    "fail_count",
                    "summary",
                    "manifest_path",
                    "created_at",
                    "updated_at",
                    "completed_at",
                },
                "attempts": {
                    "attempt_id",
                    "run_id",
                    "task_id",
                    "pid",
                    "cwd",
                    "engine",
                    "model",
                    "effort",
                    "outcome",
                    "duration_ms",
                    "error_excerpt",
                    "started_at",
                    "finished_at",
                },
                "decision_gates": {
                    "gate_id",
                    "run_id",
                    "task_id",
                    "source",
                    "repo_or_channel",
                    "title",
                    "question",
                    "options_json",
                    "artifact_ref",
                    "status",
                    "resolution",
                    "resolved_by",
                    "created_at",
                    "resolved_at",
                },
            }
            for table, cols in expected_columns.items():
                actual_cols = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table});").fetchall()
                }
                self.assertEqual(actual_cols, cols, f"Column mismatch on {table}")
        finally:
            conn.close()

        # Verify WAL/SHM sidecar permissions when present
        ledger.ensure_run("run-perm", title="Check sidecar modes")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                self.assertEqual(stat.S_IMODE(os.lstat(sidecar).st_mode), 0o600)

    def test_symlink_and_non_regular_db_paths_rejected(self) -> None:
        # 1. Dangling symlink as DB file
        dangling_db = self.tmp / "dangling.sqlite"
        os.symlink(self.tmp / "nonexistent.sqlite", dangling_db)
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(dangling_db)

        # 2. Symlink pointing to an existing regular file
        real_target = self.tmp / "real_target.sqlite"
        real_target.write_bytes(b"")
        link_db = self.tmp / "link.sqlite"
        os.symlink(real_target, link_db)
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(link_db)

        # 3. Parent directory is a symlink
        real_dir = self.tmp / "real_dir"
        real_dir.mkdir()
        link_dir = self.tmp / "link_dir"
        os.symlink(real_dir, link_dir)
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(link_dir / "ledger.sqlite")

        # 4. Pre-planted -wal symlink
        wal_trap_db = self.tmp / "trap" / "ledger.sqlite"
        wal_trap_db.parent.mkdir()
        os.symlink(real_target, Path(f"{wal_trap_db}-wal"))
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(wal_trap_db)

        # 5. Directory at DB path
        dir_as_db = self.tmp / "dir_as_db"
        dir_as_db.mkdir()
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(dir_as_db)

    def test_newer_schema_version_rejected(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("PRAGMA user_version = 99;")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(self.db_path)

    def test_no_macos_notify_module_or_osascript(self) -> None:
        notify_path = COMPANY_DIR / "lib" / "notify.py"
        self.assertFalse(notify_path.exists(), "notify.py must not be created")
        source = (COMPANY_DIR / "lib" / "run_ledger.py").read_text(encoding="utf-8")
        self.assertNotIn("osascript", source)
        sig = inspect.signature(run_ledger.RunLedger.create_decision_gate)
        self.assertNotIn("notify", sig.parameters)
        top_sig = inspect.signature(run_ledger.create_decision_gate)
        self.assertNotIn("notify", top_sig.parameters)

    # --- 2. PII & Secret Guard ---

    def test_pii_and_secret_detection_comprehensive(self) -> None:
        dirty_samples = [
            ("Gọi khách 0912345678 nhé", "vn_phone"),
            ("Số 0987.654.321 cần gia hạn", "vn_phone"),
            ("SĐT 0812-345-678", "vn_phone"),
            ("Call +84 901 234 567 now", "vn_phone"),
            ("Phone 84912345678", "vn_phone"),
            ("Zalo UID: 4968265841152141652", "zalo_uid"),
            ('{"userId": "4968265841152141652"}', "zalo_uid"),
            ('{"uid": 4968265841152141652}', "zalo_uid"),
            ("khach hang 123456789012345678", "zalo_uid"),
            ("khách hàng 1234567890123456", "zalo_uid"),
            ("recipient_id=12345678901234567890", "zalo_uid"),
            ("4968265841152141652 (zalo)", "zalo_uid"),
            ("Email khách nguyenvana@gmail.com", "personal_email"),
            ("Send to bob.tran@company.vn", "personal_email"),
            ("Key sk-proj-abcdefghijklmnopqrstuvwxyz123456", "api_key_sk"),
            ("Google AIzaSyD1234567890abcdefghijklmnopqrstuv", "api_key_google"),
            ("GitHub ghp_1234567890abcdefghij1234567890abcd", "github_token"),
            ("PAT github_pat_11AAAAAA0123456789_abcdef1234567890", "github_pat"),
            ("Slack xoxb-1234567890-1234567890-abcdefghij", "slack_token"),
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----", "private_key"),
            ("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "bearer_token"),
            ("POSTIZ_API_KEY=super_secret_postiz_value", "secret_assignment"),
            ("DB_PASSWORD=myStrongPassword123", "secret_assignment"),
            ("APP_SECRET=s3cr3tvalue999", "secret_assignment"),
            ("BOT_TOKEN=tok_abcdef123456", "secret_assignment"),
        ]
        for text, expected_code in dirty_samples:
            violations = run_ledger.find_pii_or_secret_violations(text)
            self.assertIn(
                expected_code,
                violations,
                f"Expected {expected_code!r} for {text!r}, got {violations!r}",
            )

        # Explicit allowlist for public MORETECH hotline
        self.assertIn("vn_phone", run_ledger.find_pii_or_secret_violations("Hotline 0395.656.909"))
        self.assertEqual(
            run_ledger.find_pii_or_secret_violations(
                "Hotline 0395.656.909",
                allowlisted_phones=run_ledger.PUBLIC_MORETECH_HOTLINES,
            ),
            [],
        )

        # Clean samples must have zero false positives
        clean_samples = [
            "Duyệt diff task P2-T1 trong company/lib/run_ledger.py",
            "Duyệt nháp Postiz Instagram MORETECH (post_id: cmx6f1h9t0003sf7zzvljx9a9)",
            "Chiến dịch gia hạn nhóm segment_expiring_7d (queueId: Q-20261216-01)",
            "Approve setup hook sha256: 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            "Event ts=1734330195123 completed in 1420ms",
            "Contact test@example.com or noreply@github.com or 12345+dev@users.noreply.github.com",
            "Missing POSTIZ_API_KEY in environment (no value leaked)",
        ]
        for text in clean_samples:
            self.assertEqual(
                run_ledger.find_pii_or_secret_violations(text),
                [],
                f"Unexpected violation on clean text: {text!r}",
            )

    def test_create_decision_gate_blocks_pii_and_secrets_in_all_fields(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)

        bad_cases = [
            {"title": "Gọi khách 0912345678", "question": "Duyệt?"},
            {"title": "Duyệt", "question": "Nhắn Zalo uid: 4968265841152141652?"},
            {"title": "Duyệt", "question": "OK?", "artifact_ref": "https://x.io?k=sk-1234567890abcdefghij"},
            {"title": "Duyệt", "question": "OK?", "repo_or_channel": "customer@gmail.com"},
            {
                "title": "Duyệt",
                "question": "OK?",
                "options": ["approve", {"note": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"}],
            },
        ]
        for kwargs in bad_cases:
            with self.assertRaises(ValueError) as ctx:
                ledger.create_decision_gate(source="zalo_campaign", **kwargs)
            # Ensure raw secret/PII is never echoed in the error message
            err_msg = str(ctx.exception)
            self.assertNotIn("0912345678", err_msg)
            self.assertNotIn("4968265841152141652", err_msg)
            self.assertNotIn("sk-1234567890abcdefghij", err_msg)
            self.assertNotIn("customer@gmail.com", err_msg)
            self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", err_msg)

        # Nothing must have been persisted
        self.assertEqual(ledger.list_needs_you(status="all")["count"], 0)

    def test_sanitize_error_excerpt_and_attempt_redaction(self) -> None:
        raw_err = (
            "HTTP 401 failed with Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 "
            "POSTIZ_API_KEY=realkey999888 sk-proj-1234567890abcdefghijklmnop "
            "customer 0912.345.678 uid=4968265841152141652 alice@gmail.com\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n"
            "-----END OPENSSH PRIVATE KEY-----"
        )
        sanitized = run_ledger.sanitize_error_excerpt(raw_err, max_len=400)
        self.assertLessEqual(len(sanitized), 400)
        for secret in (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "realkey999888",
            "sk-proj-1234567890abcdefghijklmnop",
            "0912.345.678",
            "4968265841152141652",
            "alice@gmail.com",
            "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=",
        ):
            self.assertNotIn(secret, sanitized)
        # Idempotent: sanitized text must pass PII/secret check with zero violations
        self.assertEqual(run_ledger.find_pii_or_secret_violations(sanitized), [])

        # Verify record_attempt_finish stores redacted error_excerpt in SQLite
        ledger = run_ledger.RunLedger(self.db_path)
        ledger.ensure_run("run-redact", title="Redaction test")
        ledger.record_task_start("run-redact", "T1", "coder")
        att_id = ledger.record_attempt_start("run-redact", "T1", "codex", "gpt-5.4")
        finished = ledger.record_attempt_finish(att_id, "failed", error_excerpt=raw_err)
        self.assertEqual(run_ledger.find_pii_or_secret_violations(finished["error_excerpt"]), [])
        self.assertNotIn("realkey999888", finished["error_excerpt"])
        self.assertNotIn("0912.345.678", finished["error_excerpt"])

        # Truncated PEM without END marker must still be completely redacted
        trunc_pem = "Error loading key:\n-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw"
        sanitized_pem = run_ledger.sanitize_error_excerpt(trunc_pem, max_len=200)
        self.assertNotIn("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw", sanitized_pem)
        self.assertEqual(run_ledger.find_pii_or_secret_violations(sanitized_pem), [])

        # Secret spanning across max_len truncation boundary must be redacted before truncation
        boundary_err = ("x" * 392) + " sk-proj-1234567890abcdefghijklmnop"
        sanitized_boundary = run_ledger.sanitize_error_excerpt(boundary_err, max_len=400)
        self.assertLessEqual(len(sanitized_boundary), 400)
        self.assertNotIn("sk-proj-1234", sanitized_boundary)
        self.assertEqual(run_ledger.find_pii_or_secret_violations(sanitized_boundary), [])

    def test_sanitize_preserves_original_text_around_normalized_phone_and_scalar(self) -> None:
        text = (
            "ﬁnance cafe\u0301 ０９１２３４５６７８\n"
            "api_key: |\n  synthetic-line-one\n  synthetic-line-two\n"
            "service: demo\n"
            "endpoint=postgres://demo:synthetic-pass@db.internal:5432/app"
        )
        sanitized = run_ledger.sanitize_error_excerpt(text)
        self.assertIn("ﬁnance cafe\u0301 [REDACTED:vn_phone]", sanitized)
        self.assertIn("service: demo", sanitized)
        self.assertIn("@db.internal:5432/app", sanitized)
        for raw in ("０９１２３４５６７８", "synthetic-line", "synthetic-pass"):
            self.assertNotIn(raw, sanitized)
        self.assertEqual(run_ledger.find_pii_or_secret_violations(sanitized), [])

    # --- 3. Full Run / Task / Attempt Lifecycle ---

    def test_run_task_attempt_lifecycle_and_fail_count(self) -> None:
        repo = self.tmp / "repo-alpha"
        repo.mkdir()
        wt = repo / ".orch-worktrees" / "P2-T1"
        wt.mkdir(parents=True)

        ledger = run_ledger.RunLedger(self.db_path)
        run = ledger.ensure_run(
            "run-alpha",
            kind="engineering",
            repo_path=repo,
            title="Alpha Upgrade",
            spec_path="/tmp/spec.md",
        )
        self.assertEqual(run["status"], "active")
        self.assertIsNone(run["completed_at"])

        task = ledger.record_task_start("run-alpha", "P2-T1", "coder", title="Build ledger", worktree_path=wt)
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["fail_count"], 0)
        self.assertIn(os.path.realpath(wt), ledger.list_active_worktree_paths(repo_path=repo))

        att1 = ledger.record_attempt_start("run-alpha", "P2-T1", "codex", "gpt-5.4", effort="high", pid=1234, cwd=wt)
        att1_done = ledger.record_attempt_finish(att1, "quota_exceeded", duration_ms=1500, error_excerpt="429 rate limit")
        self.assertEqual(att1_done["outcome"], "quota_exceeded")
        self.assertEqual(att1_done["duration_ms"], 1500)

        t_fail1 = ledger.record_task_finish("run-alpha", "P2-T1", "failed", summary="Quota hit", increment_fail=True)
        self.assertEqual(t_fail1["fail_count"], 1)
        self.assertEqual(t_fail1["run_status"], "failed")

        # Restart same task -> fail_count must be preserved, not reset
        t_retry = ledger.record_task_start("run-alpha", "P2-T1", "coder", worktree_path=wt)
        self.assertEqual(t_retry["fail_count"], 1)
        self.assertEqual(t_retry["status"], "running")
        self.assertEqual(ledger.get_run("run-alpha")["status"], "active")

        att2 = ledger.record_attempt_start("run-alpha", "P2-T1", "antigravity", "gemini-3.1-pro", pid=5678, cwd=wt)
        att2_done = ledger.record_attempt_finish(att2, "ok")
        self.assertGreaterEqual(att2_done["duration_ms"], 0)

        t_ok = ledger.record_task_finish(
            "run-alpha",
            "P2-T1",
            "completed",
            summary="Ledger done",
            manifest_path="/tmp/manifest.json",
            increment_fail=False,
        )
        self.assertEqual(t_ok["fail_count"], 0)
        self.assertEqual(t_ok["status"], "completed")
        self.assertEqual(t_ok["run_status"], "completed")
        self.assertIsNotNone(t_ok["completed_at"])

        # Completed task worktree is no longer active
        self.assertEqual(ledger.list_active_worktree_paths(repo_path=repo), set())
        self.assertEqual(ledger.list_known_repo_paths(), [os.path.realpath(repo)])

        # Verify list_attempts filtering
        all_attempts = ledger.list_attempts(window_hours=24.0)
        self.assertEqual(len(all_attempts), 2)
        self.assertEqual(len(ledger.list_attempts(window_hours=24.0, engine="codex")), 1)
        self.assertEqual(len(ledger.list_attempts(window_hours=24.0, model="gemini-3.1-pro")), 1)

        ledger.record_task_start("run-alpha", "P2-T1", "coder")
        failed_again = ledger.record_task_finish("run-alpha", "P2-T1", "failed", increment_fail=True)
        self.assertEqual(failed_again["fail_count"], 1)

    # --- 4. Decision Gates, Deduplication & First-Answer-Wins ---

    def test_decision_gate_dedup_and_first_answer_wins(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)
        ledger.ensure_run("run-gate", title="Gate Flow")
        ledger.record_task_start("run-gate", "T1", "coder")

        g1 = ledger.create_decision_gate(
            source="worker_decision",
            title="Choose schema migration",
            question="Should we drop legacy column?",
            repo_or_channel="agent-company",
            options=["approve", "reject"],
            run_id="run-gate",
            task_id="T1",
            artifact_ref="spec.md#L120",
        )
        self.assertEqual(g1["status"], "pending")
        self.assertFalse(g1["deduplicated"])
        self.assertEqual(g1["options"], ["approve", "reject"])
        self.assertEqual(ledger.get_run("run-gate")["status"], "waiting_decision")

        # Duplicate pending gate returns same gate_id
        g1_dup = ledger.create_decision_gate(
            source="worker_decision",
            title="Choose schema migration",
            question="Should we drop legacy column?",
            repo_or_channel="agent-company",
            options=["approve", "reject"],
            run_id="run-gate",
            task_id="T1",
            artifact_ref="spec.md#L120",
        )
        self.assertTrue(g1_dup["deduplicated"])
        self.assertEqual(g1_dup["gate_id"], g1["gate_id"])

        # Second distinct pending gate on same run
        g2 = ledger.create_decision_gate(
            source="code_diff",
            title="Review diff",
            question="Approve diff?",
            repo_or_channel="agent-company",
            run_id="run-gate",
            task_id="T1",
        )
        self.assertNotEqual(g2["gate_id"], g1["gate_id"])

        # Resolving g1 while g2 is still pending keeps run in waiting_decision
        r1 = ledger.resolve_decision_gate(g1["gate_id"], "approved", resolution="Keep column", resolved_by="owner")
        self.assertEqual(r1["status"], "approved")
        self.assertFalse(r1["already_resolved"])
        self.assertFalse(r1["conflict"])
        self.assertEqual(ledger.get_run("run-gate")["status"], "waiting_decision")

        # Idempotent re-resolve with SAME decision does not overwrite original note
        r1_again = ledger.resolve_decision_gate(
            g1["gate_id"], "approved", resolution="Different note", resolved_by="other_user"
        )
        self.assertTrue(r1_again["already_resolved"])
        self.assertFalse(r1_again["conflict"])
        self.assertEqual(r1_again["resolution"], "Keep column")
        self.assertEqual(r1_again["resolved_by"], "owner")

        # Conflicting resolve with DIFFERENT decision returns conflict without overwriting
        r1_conflict = ledger.resolve_decision_gate(
            g1["gate_id"], "rejected", resolution="Changed mind", resolved_by="other_user"
        )
        self.assertEqual(r1_conflict["status"], "conflict")
        self.assertTrue(r1_conflict["conflict"])
        self.assertEqual(r1_conflict["existing_decision"], "approved")
        self.assertEqual(ledger.get_gate(g1["gate_id"])["status"], "approved")
        self.assertEqual(ledger.get_gate(g1["gate_id"])["resolution"], "Keep column")

        # Resolving final pending gate g2 restores run status to active
        r2 = ledger.resolve_decision_gate(g2["gate_id"], "resolved", resolution="LGTM")
        self.assertFalse(r2["conflict"])
        self.assertEqual(ledger.get_run("run-gate")["status"], "active")

        # Unknown gate raises KeyError
        with self.assertRaises(KeyError):
            ledger.resolve_decision_gate("gate_nonexistent", "approved")

    def test_list_needs_you_and_list_runs_status(self) -> None:
        repo_a = self.tmp / "repo-a"
        repo_b = self.tmp / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()

        ledger = run_ledger.RunLedger(self.db_path)
        ledger.ensure_run("run-a", repo_path=repo_a, title="Repo A")
        ledger.record_task_start("run-a", "T1", "coder")

        ledger.ensure_run("run-b", repo_path=repo_b, title="Repo B")
        ledger.record_task_start("run-b", "T1", "coder")
        ledger.record_task_finish("run-b", "T1", "completed", summary="Done")

        g_postiz = ledger.create_decision_gate(
            source="postiz_draft",
            title="Duyệt bài IG MORETECH",
            question="Duyệt bản nháp post_id cmx6f1h9t0003sf7zzvljx9a9?",
            repo_or_channel="MORETECH-IG",
            artifact_ref="cmx6f1h9t0003sf7zzvljx9a9",
        )
        g_code = ledger.create_decision_gate(
            source="code_diff",
            title="Duyệt diff Repo A",
            question="Merge?",
            repo_or_channel=str(repo_a),
            run_id="run-a",
            task_id="T1",
        )

        needs_all = ledger.list_needs_you(status="pending")
        self.assertEqual(needs_all["count"], 2)
        self.assertEqual(needs_all["pending_total"], 2)

        needs_postiz = ledger.list_needs_you(status="pending", source="postiz_draft")
        self.assertEqual(needs_postiz["count"], 1)
        self.assertEqual(needs_postiz["items"][0]["gate_id"], g_postiz["gate_id"])

        summary = ledger.list_runs_status()
        self.assertEqual(summary["needs_you_count"], 2)
        self.assertEqual(len(summary["running"]), 1)
        self.assertEqual(summary["running"][0]["run_id"], "run-a")
        self.assertEqual(summary["running"][0]["pending_gates_count"], 1)
        self.assertEqual(len(summary["recent_finished"]), 1)
        self.assertEqual(summary["recent_finished"][0]["run_id"], "run-b")
        self.assertEqual(len(summary["runs"]), 2)

        # Repo filter narrows runs and needs_you_count
        summary_a = ledger.list_runs_status(repo_path=repo_a)
        self.assertEqual([r["run_id"] for r in summary_a["runs"]], ["run-a"])
        self.assertEqual(summary_a["needs_you_count"], 1)
        self.assertEqual(g_code["run_id"], "run-a")

        # Top-level convenience wrappers honour db_path
        top_needs = run_ledger.list_needs_you(db_path=self.db_path)
        self.assertEqual(top_needs["count"], 2)
        top_status = run_ledger.list_runs_status(db_path=self.db_path)
        self.assertEqual(top_status["needs_you_count"], 2)

    def test_time_window_filters_and_foreign_key_cascades(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)
        ledger.ensure_run("run-old", title="Old Completed Run")
        ledger.record_task_start("run-old", "T1", "coder")
        att_old = ledger.record_attempt_start("run-old", "T1", "codex", "gpt-5.4")
        ledger.record_attempt_finish(att_old, "ok", duration_ms=100)
        ledger.record_task_finish("run-old", "T1", "completed", summary="Old done")
        gate_old = ledger.create_decision_gate(
            source="code_diff",
            title="Old diff",
            question="Approve?",
            run_id="run-old",
            task_id="T1",
        )
        # PII guard also protects resolve_decision_gate resolution text
        with self.assertRaises(ValueError):
            ledger.resolve_decision_gate(gate_old["gate_id"], "approved", resolution="Call 0912345678")
        ledger.resolve_decision_gate(gate_old["gate_id"], "approved", resolution="Approved cleanly")
        ledger.record_task_finish("run-old", "T1", "completed", summary="Old done")

        # Backdate run-old and att_old by 48 hours
        old_ts = time.time() - 48 * 3600
        conn = ledger._open_connection()
        try:
            conn.execute(
                "UPDATE runs SET updated_at = ?, completed_at = ? WHERE run_id = ?",
                (old_ts, old_ts, "run-old"),
            )
            conn.execute(
                "UPDATE attempts SET started_at = ?, finished_at = ? WHERE attempt_id = ?",
                (old_ts, old_ts, att_old),
            )
        finally:
            conn.close()

        # Excluded from 24h window when include_completed=False, included when True
        recent = ledger.list_runs_status(include_completed=False, recent_hours=24.0)
        self.assertEqual(recent["runs"], [])
        all_runs = ledger.list_runs_status(include_completed=True, recent_hours=24.0)
        self.assertEqual([r["run_id"] for r in all_runs["runs"]], ["run-old"])

        # Attempt excluded from 24h window, included in 72h window
        self.assertEqual(ledger.list_attempts(window_hours=24.0), [])
        self.assertEqual(len(ledger.list_attempts(window_hours=72.0)), 1)

        # Verify FK ON DELETE CASCADE (tasks/attempts) and ON DELETE SET NULL (decision_gates.run_id)
        conn = ledger._open_connection()
        try:
            conn.execute("DELETE FROM runs WHERE run_id = ?", ("run-old",))
            tasks_left = conn.execute("SELECT COUNT(*) FROM tasks WHERE run_id = ?", ("run-old",)).fetchone()[0]
            attempts_left = conn.execute("SELECT COUNT(*) FROM attempts WHERE run_id = ?", ("run-old",)).fetchone()[0]
            gate_row = conn.execute(
                "SELECT run_id FROM decision_gates WHERE gate_id = ?",
                (gate_old["gate_id"],),
            ).fetchone()
            self.assertEqual(tasks_left, 0)
            self.assertEqual(attempts_left, 0)
            self.assertIsNotNone(gate_row)
            self.assertIsNone(gate_row["run_id"])
        finally:
            conn.close()

    # --- 5. infer_run_and_task ---

    def test_infer_run_and_task(self) -> None:
        # 1. Explicit env_run_id takes precedence
        r, t = run_ledger.infer_run_and_task(
            "Task P2-T1 (spec: /x/.cache/company-runs/orca-upgrade/spec.md)",
            role="coder",
            cwd="/tmp/agent-company",
            slot="coder-1",
            env_run_id="manual-run-42",
        )
        self.assertEqual((r, t), ("manual-run-42", "P2-T1"))

        # 2. Spec path slug when env_run_id is empty
        r, t = run_ledger.infer_run_and_task(
            "Task P2-T3 (spec: /Users/a/.cache/company-runs/agent-company-orca-upgrade/spec.md)",
            role="coder",
            cwd="/tmp/agent-company",
            slot="coder-1",
            env_run_id="",
        )
        self.assertEqual((r, t), ("agent-company-orca-upgrade", "P2-T3"))

        # 3. Hash the primary repo path, unwrapping .orch-worktrees/<id>
        brief = "Refactor authentication middleware"
        primary_repo = self.tmp / "my-app"
        r, t = run_ledger.infer_run_and_task(
            brief,
            role="coder",
            cwd=str(primary_repo / ".orch-worktrees" / "T9"),
            slot="coder-2",
            env_run_id="",
        )
        repo_hash = hashlib.sha1(os.fsencode(primary_repo)).hexdigest()[:6]
        brief_hash = hashlib.sha1(brief.encode()).hexdigest()[:8]
        self.assertEqual((r, t), (f"repo:my-app-{repo_hash}", f"coder-2-{brief_hash}"))

        # 4. CREW_RUN_ID env var used when env_run_id is None
        with mock.patch.dict(os.environ, {"CREW_RUN_ID": "env-run-99"}, clear=False):
            r, t = run_ledger.infer_run_and_task(
                "task_id=T7 build tests",
                role="qa",
                cwd="/Users/dev/demo-repo",
                slot="qa-1",
            )
        self.assertEqual((r, t), ("env-run-99", "T7"))

    def test_fallback_run_and_task_ids_distinguish_repo_paths_and_briefs(self) -> None:
        briefs = (
            "This task requires approval",
            "Task is to clean up unused imports",
            "Refactor the parser",
            "Add coverage for config",
        )
        infer = run_ledger.infer_run_and_task
        ids = {infer(brief, "coder", "/a/app", "coder-0", "")[1] for brief in briefs}
        self.assertEqual(len(ids), 4)
        for brief in briefs:
            _, task_id = infer(brief, "coder", "/a/app", "coder-0", "")
            self.assertRegex(task_id, r"^coder-0-[a-f0-9]{8}$")
            self.assertEqual(infer(f"\n {brief}  ", "coder", "/a/app", "coder-0", "")[1], task_id)
        self.assertNotEqual(
            infer(briefs[0], "coder", "/a/app", "coder-0", "")[0],
            infer(briefs[0], "coder", "/b/app", "coder-0", "")[0],
        )
        for brief, expected in (("Task PLAN", "PLAN"), ("task_id: abc-1", "abc-1")):
            self.assertEqual(infer(brief, "coder", "/a/app", "coder-0", "")[1], expected)

    def test_fallback_run_id_uses_the_primary_repo_for_a_worktree_symlink(self) -> None:
        repo = self.tmp / "app"
        worktree = repo / ".orch-worktrees" / "T1"
        worktree.mkdir(parents=True)
        alias = self.tmp / "linked-worktree"
        alias.symlink_to(worktree, target_is_directory=True)
        digest = hashlib.sha1(os.fsencode(repo)).hexdigest()[:6]

        run_id, _ = run_ledger.infer_run_and_task("Tighten tests", "coder", str(alias), "coder-0", "")
        direct_run_id, _ = run_ledger.infer_run_and_task("Tighten tests", "coder", str(worktree), "coder-0", "")
        self.assertEqual(run_id, f"repo:app-{digest}")
        self.assertEqual(run_id, direct_run_id)

    # --- 6. Concurrency Stress Tests (>= 8 threads, WAL + BEGIN IMMEDIATE) ---

    def test_concurrent_writes_from_12_threads_no_database_locked(self) -> None:
        num_threads = 12
        tasks_per_thread = 5
        barrier = threading.Barrier(num_threads)
        errors: list[BaseException] = []
        errors_lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=10.0)
                # Each thread creates its own RunLedger instance to stress WAL init + concurrent writes
                ledger = run_ledger.RunLedger(self.db_path)
                run_id = f"concurrent-run-{idx}"
                ledger.ensure_run(run_id, repo_path=self.tmp / f"repo-{idx}", title=f"Run {idx}")
                for t in range(tasks_per_thread):
                    task_id = f"T-{idx}-{t}"
                    ledger.record_task_start(run_id, task_id, "coder", title=f"Task {t}")
                    att_id = ledger.record_attempt_start(
                        run_id, task_id, "codex", "gpt-5.4", pid=1000 + idx
                    )
                    ledger.record_attempt_finish(att_id, "ok", duration_ms=50 + t)
                    ledger.record_task_finish(run_id, task_id, "completed", summary=f"Done {t}")
                gate = ledger.create_decision_gate(
                    source="code_diff",
                    title=f"Diff {idx}",
                    question=f"Approve run {idx}?",
                    repo_or_channel=f"repo-{idx}",
                    run_id=run_id,
                )
                ledger.resolve_decision_gate(gate["gate_id"], "approved", resolution="OK")
                ledger.list_runs_status()
            except BaseException as exc:  # noqa: BLE001
                with errors_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30.0)
            self.assertFalse(th.is_alive(), "Worker thread timed out")

        self.assertEqual(errors, [], f"Concurrent SQLite errors occurred: {errors!r}")

        ledger = run_ledger.RunLedger(self.db_path)
        status = ledger.list_runs_status(include_completed=True, limit=50)
        self.assertEqual(len(status["runs"]), num_threads)
        self.assertEqual(status["needs_you_count"], 0)
        attempts = ledger.list_attempts(window_hours=24.0)
        self.assertEqual(len(attempts), num_threads * tasks_per_thread)

    def test_concurrent_resolve_decision_gate_first_answer_wins(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)
        gate = ledger.create_decision_gate(
            source="worker_decision",
            title="Race test",
            question="Approve or reject?",
            repo_or_channel="agent-company",
        )
        gate_id = gate["gate_id"]

        num_threads = 10
        barrier = threading.Barrier(num_threads)
        results: list[dict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def racer(idx: int) -> None:
            decision = "approved" if idx % 2 == 0 else "rejected"
            try:
                barrier.wait(timeout=10.0)
                res = run_ledger.resolve_decision_gate(
                    gate_id,
                    decision,
                    resolution=f"by thread {idx}",
                    resolved_by=f"user-{idx}",
                    db_path=self.db_path,
                )
                with lock:
                    results.append(res)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=racer, args=(i,)) for i in range(num_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=20.0)
            self.assertFalse(th.is_alive())

        self.assertEqual(errors, [], f"Race errors: {errors!r}")
        self.assertEqual(len(results), num_threads)

        winners = [r for r in results if not r["already_resolved"] and not r["conflict"]]
        same_dups = [r for r in results if r["already_resolved"] and not r["conflict"]]
        conflicts = [r for r in results if r["conflict"] and r["status"] == "conflict"]

        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner, got {winners!r}")
        self.assertEqual(len(same_dups), (num_threads // 2) - 1)
        self.assertEqual(len(conflicts), num_threads // 2)

        final_gate = ledger.get_gate(gate_id)
        self.assertEqual(final_gate["status"], winners[0]["decision"])
        self.assertEqual(final_gate["resolution"], winners[0]["resolution"])
        self.assertEqual(final_gate["resolved_by"], winners[0]["resolved_by"])

    # --- 7. Security Regression Tests (P2-T6 audit remediation) ---

    def test_redos_linear_time_on_adversarial_whitespace(self) -> None:
        payloads = [
            "id" + (" " * 2000) + "X",
            "zalo" + (" " * 2000) + "X",
            "4968265841152141652" + (" " * 2000) + "X",
            "POSTIZ_API_KEY" + (" " * 2000) + "X",
            "Bearer" + (" " * 2000) + "X",
            "09" + (" " * 2000) + "X",
        ]
        for payload in payloads:
            t0 = time.perf_counter()
            run_ledger.find_pii_or_secret_violations(payload)
            run_ledger.sanitize_error_excerpt(payload, max_len=200)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.05, f"Regex took too long ({elapsed:.3f}s) on payload prefix {payload[:20]!r}")

    def test_json_credentials_headers_redacted_bypass_and_phone_zalo_variants(self) -> None:
        samples = [
            ('{"POSTIZ_API_KEY": "real_postiz_secret_123"}', "secret_assignment", "real_postiz_secret_123"),
            ('{"password": "myStrongPassword123"}', "secret_assignment", "myStrongPassword123"),
            ("x-api-key: live_header_secret_456", "secret_assignment", "live_header_secret_456"),
            ("POSTIZ_API_KEY=[REDACTED]secret_leak", "secret_assignment", "secret_leak"),
            ("Bearer [REDACTED]secret_bearer_leak", "bearer_token", "secret_bearer_leak"),
            ("Gọi (+84) 912-345-678 ngay", "vn_phone", "912-345-678"),
            ("SĐT 0912  345  678 nhé", "vn_phone", "0912  345  678"),
            ("Liên hệ Zalo (4968265841152141652) để xác nhận", "zalo_uid", "4968265841152141652"),
        ]
        for text, expected_code, secret_sub in samples:
            violations = run_ledger.find_pii_or_secret_violations(text)
            self.assertIn(expected_code, violations, f"Expected {expected_code!r} for {text!r}, got {violations!r}")
            sanitized = run_ledger.sanitize_error_excerpt(text, max_len=300)
            self.assertNotIn(secret_sub, sanitized, f"Secret leaked after sanitize: {sanitized!r}")
            self.assertEqual(
                run_ledger.find_pii_or_secret_violations(sanitized),
                [],
                f"Sanitized text still flagged: {sanitized!r}",
            )

    def test_ancestor_symlink_rejected_and_existing_shared_dir_not_chmodded(self) -> None:
        # 1. Symlink ancestor with non-existent child subdir must be rejected before creating subdir
        real_target_dir = self.tmp / "real_target_dir"
        real_target_dir.mkdir()
        sym_ancestor = self.tmp / "sym_ancestor"
        os.symlink(real_target_dir, sym_ancestor)
        nested_db = sym_ancestor / "new_subdir" / "ledger.sqlite"
        with self.assertRaises(ValueError):
            run_ledger.RunLedger(nested_db)
        self.assertFalse((real_target_dir / "new_subdir").exists())

        # 2. Pre-existing non-dedicated directory (0o755 with other files) must NOT be chmodded to 0o700
        shared_dir = self.tmp / "shared_workspace"
        shared_dir.mkdir(mode=0o755)
        os.chmod(shared_dir, 0o755)
        (shared_dir / "unrelated_app.txt").write_text("keep permissions\n", encoding="utf-8")
        shared_db = shared_dir / "ledger.sqlite"
        run_ledger.RunLedger(shared_db)
        self.assertEqual(stat.S_IMODE(os.lstat(shared_dir).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.lstat(shared_db).st_mode), 0o600)

    def test_non_finite_hours_and_invalid_limit_rejected(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)
        for bad_hours in (0, -1.0, float("inf"), float("-inf"), float("nan"), True):
            with self.assertRaises(ValueError):
                ledger.list_attempts(window_hours=bad_hours)
        for bad_recent in (-0.5, float("inf"), float("nan"), False):
            with self.assertRaises(ValueError):
                ledger.list_runs_status(recent_hours=bad_recent)
        for bad_limit in (0, -5, 1.5, True, "10"):
            with self.assertRaises(ValueError):
                ledger.list_needs_you(limit=bad_limit)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                ledger.list_runs_status(limit=bad_limit)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
