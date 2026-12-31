"""Unit & CLI/MCP integration tests for Phase 2 tools in company/tools.py & company/mcp_server.py.

Run with either:
  python3 -B -m unittest company/test_tools_ledger_mcp.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_tools_ledger_mcp.py
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

import tools  # noqa: E402
from lib import run_ledger  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


class ToolsLedgerMcpTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.runs_dir / "ledger.sqlite"
        self.env_patch = {
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.db_path),
            "CREW_TRUSTED_HOOKS_PATH": str(self.runs_dir / "trusted_hooks.json"),
            "CREW_QUOTA_LIMIT": "0",
        }
        self.enterContext(mock.patch.dict(os.environ, self.env_patch))
        os.environ.pop("CREW_WORKER", None)

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def _run_cli(self, tool_name: str, payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **self.env_patch}
        env.pop("CREW_WORKER", None)
        return subprocess.run(
            [sys.executable, "-B", str(COMPANY_DIR / "tools.py"), tool_name, json.dumps(payload)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    # --- 1. Python API & CLI for all 5 new ledger/health tools ---

    def test_five_new_tools_python_api_and_cli_roundtrip(self) -> None:
        # Confirm no notify parameter on create_decision_gate
        self.assertNotIn("notify", inspect.signature(tools.create_decision_gate).parameters)
        self.assertEqual(len(tools.CLI_TOOLS), 22)

        with mock.patch.dict(os.environ, self.env_patch, clear=False):
            # Read-only tools must NOT create DB when it does not exist yet
            self.assertFalse(self.db_path.exists())
            empty_ny = tools.list_needs_you()
            self.assertEqual(empty_ny["status"], "ok")
            self.assertEqual(empty_ny["count"], 0)
            empty_runs = tools.list_runs_status()
            self.assertEqual(empty_runs["status"], "ok")
            self.assertEqual(empty_runs["runs"], [])
            empty_health = tools.get_engine_health()
            self.assertEqual(empty_health["status"], "ok")
            self.assertFalse(self.db_path.exists())

            # Seed one run + attempt in ledger
            ledger = run_ledger.RunLedger(self.db_path)
            ledger.ensure_run("run-p2t4", repo_path=str(self.tmp / "repo1"), title="P2-T4 Run")
            ledger.record_task_start("run-p2t4", "T1", "coder")
            att = ledger.record_attempt_start("run-p2t4", "T1", "codex", "gpt-6.2-sol")
            ledger.record_attempt_finish(att, "ok", duration_ms=1500)

            # 1) create_decision_gate via Python API
            gate = tools.create_decision_gate(
                source="zalo_campaign",
                title="Duyệt chiến dịch gia hạn",
                question="Duyệt gửi nhóm segment_expiring_7d?",
                repo_or_channel="MORETECH_SUPPORT",
                options=["approved", "rejected"],
                run_id="run-p2t4",
                task_id="T1",
                artifact_ref="Q-20261216-01",
            )
            self.assertEqual(gate["status"], "pending")
            gate_id = gate["gate_id"]

            # 2) list_needs_you via CLI
            res_ny = self._run_cli("list_needs_you", {"status": "pending", "source": "zalo_campaign"})
            self.assertEqual(res_ny.returncode, 0, res_ny.stderr)
            ny_data = json.loads(res_ny.stdout)
            self.assertEqual(ny_data["count"], 1)
            self.assertEqual(ny_data["items"][0]["gate_id"], gate_id)

            # 3) list_runs_status via CLI
            res_runs = self._run_cli("list_runs_status", {"include_completed": True})
            self.assertEqual(res_runs.returncode, 0, res_runs.stderr)
            runs_data = json.loads(res_runs.stdout)
            self.assertEqual(runs_data["needs_you_count"], 1)
            self.assertEqual(len(runs_data["running"]), 1)

            # 4) get_engine_health via CLI
            res_health = self._run_cli("get_engine_health", {"window_hours": 24.0})
            self.assertEqual(res_health.returncode, 0, res_health.stderr)
            health_data = json.loads(res_health.stdout)
            self.assertEqual(health_data["status"], "ok")
            self.assertEqual(health_data["models_by_label"]["codex/gpt-6.2-sol"]["ok_count"], 1)

            # 5) resolve_decision_gate via CLI -> idempotent -> conflict -> not found
            res_ok = self._run_cli(
                "resolve_decision_gate",
                {"gate_id": gate_id, "decision": "approved", "resolution": "Approved by owner"},
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            ok_data = json.loads(res_ok.stdout)
            self.assertEqual(ok_data["status"], "approved")
            self.assertFalse(ok_data["conflict"])

            idem = tools.resolve_decision_gate(gate_id, "approved", resolution="Second note")
            self.assertTrue(idem["already_resolved"])
            self.assertFalse(idem["conflict"])
            self.assertEqual(idem["resolution"], "Approved by owner")

            conflict = tools.resolve_decision_gate(gate_id, "rejected", resolution="Changed mind")
            self.assertEqual(conflict["status"], "conflict")
            self.assertTrue(conflict["conflict"])
            self.assertEqual(conflict["existing_decision"], "approved")

            missing = tools.resolve_decision_gate("gate_missing", "approved")
            self.assertEqual(missing["status"], "error")
            self.assertTrue(missing.get("not_found"))

    def test_create_decision_gate_rejects_pii_and_secrets_cleanly(self) -> None:
        bad_payloads = [
            {"source": "zalo_campaign", "title": "Khách 0912345678", "question": "Duyệt?"},
            {"source": "zalo_campaign", "title": "Duyệt", "question": "Nhắn uid: 4968265841152141652"},
            {
                "source": "code_diff",
                "title": "Duyệt diff",
                "question": "Check?",
                "artifact_ref": "sk-proj-1234567890abcdefghijklmnop",
            },
        ]
        for payload in bad_payloads:
            # Python API returns error dict without raising
            res_api = tools.create_decision_gate(**payload, db_path=str(self.db_path))
            self.assertEqual(res_api["status"], "error", f"Expected error for {payload!r}")
            self.assertNotIn("0912345678", res_api["error"])
            self.assertNotIn("4968265841152141652", res_api["error"])
            self.assertNotIn("sk-proj-1234567890abcdefghijklmnop", res_api["error"])

            # CLI returns non-zero with clean JSON error (no traceback)
            cli = self._run_cli("create_decision_gate", payload)
            self.assertNotEqual(cli.returncode, 0)
            self.assertNotIn("Traceback", cli.stderr)
            self.assertEqual(json.loads(cli.stdout)["status"], "error")

    # --- 2. publish_to_postiz record_gate=False vs True ---

    def test_publish_to_postiz_record_gate_flag(self) -> None:
        env_file = self.tmp / "postiz.env"
        cache_path = self.tmp / "media-cache.json"
        postiz_env = {
            **self.env_patch,
            "POSTIZ_API_URL": "https://postiz.example.com",
            "POSTIZ_API_KEY": "test-api-key",
            "POSTIZ_ENV_FILE": str(env_file),
            "POSTIZ_MEDIA_CACHE": str(cache_path),
        }

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            if url.endswith("/integrations"):
                return _FakeHTTPResponse([{"id": "ig-1", "providerIdentifier": "instagram"}])
            if url.endswith("/posts"):
                return _FakeHTTPResponse([{"postId": "post-draft-777"}], status=201)
            raise AssertionError(f"Unexpected URL: {url}")

        had_httpx = "httpx" in sys.modules
        saved_httpx = sys.modules.get("httpx")
        sys.modules["httpx"] = None
        try:
            with mock.patch.dict(os.environ, postiz_env, clear=False), mock.patch.object(tools,"_postiz_authorize",return_value=None):
                with mock.patch.object(tools, "_postiz_urlopen", side_effect=fake_urlopen):
                    # Default record_gate=False must NOT create or write ledger DB
                    res_default = tools.publish_to_postiz(
                        integration_id="ig-1",
                        content="Bài nháp test mặc định",
                        scheduled_at_iso="2026-12-20T09:00:00+07:00",
                        post_type="draft",
                    )
                    self.assertEqual(res_default["status"], "success")
                    self.assertEqual(res_default["post_id"], "post-draft-777")
                    self.assertNotIn("gate_id", res_default)
                    self.assertFalse(self.db_path.exists())

                    # record_gate=True on draft creates postiz_draft gate with artifact_ref=post_id
                    res_gated = tools.publish_to_postiz(
                        integration_id="ig-1",
                        content="Bài nháp có mở gate",
                        scheduled_at_iso="2026-12-20T09:00:00+07:00",
                        post_type="draft",
                        record_gate=True,
                    )
                    self.assertEqual(res_gated["status"], "success")
                    self.assertTrue(res_gated.get("gate_id", "").startswith("gate_"))

                    gates = tools.list_needs_you(status="pending", source="postiz_draft")
                    self.assertEqual(gates["count"], 1)
                    self.assertEqual(gates["items"][0]["gate_id"], res_gated["gate_id"])
                    self.assertEqual(gates["items"][0]["artifact_ref"], "post-draft-777")
                    self.assertEqual(gates["items"][0]["repo_or_channel"], "ig-1")

                    # record_gate=True on schedule (not draft) does not create an extra postiz_draft gate
                    res_sched = tools.publish_to_postiz(
                        integration_id="ig-1",
                        content="Bài lên lịch",
                        scheduled_at_iso="2026-12-21T09:00:00+07:00",
                        post_type="schedule",
                        record_gate=True,
                    )
                    self.assertEqual(res_sched["status"], "success")
                    self.assertNotIn("gate_id", res_sched)
                    self.assertEqual(tools.list_needs_you(status="pending", source="postiz_draft")["count"], 1)
        finally:
            if had_httpx:
                sys.modules["httpx"] = saved_httpx
            else:
                sys.modules.pop("httpx", None)

    # --- 3. Worktree list/reclaim protection via Run Ledger ---

    def test_worktrees_protect_active_ledger_tasks_and_include_ledger_repos(self) -> None:
        repo1 = self.tmp / "repo-one"
        repo2 = self.tmp / "repo-two"
        _init_git_repo(repo1)
        _init_git_repo(repo2)

        with mock.patch.dict(os.environ, self.env_patch, clear=False):
            wt_active = tools.create_task_worktree("T-ACTIVE", repo_path=str(repo1))
            wt_stale = tools.create_task_worktree("T-STALE", repo_path=str(repo1))
            wt_repo2 = tools.create_task_worktree("T-R2", repo_path=str(repo2))
            self.assertEqual(wt_active["status"], "success")
            self.assertEqual(wt_stale["status"], "success")
            self.assertEqual(wt_repo2["status"], "success")

            # Listing before ledger DB exists must not create DB
            self.assertFalse(self.db_path.exists())
            pre_list = tools.list_task_worktrees(repo_path=str(repo1))
            self.assertEqual(pre_list["status"], "success")
            self.assertFalse(self.db_path.exists())

            # Record T-ACTIVE as running in repo1 and repo2 as a known repo in ledger
            ledger = run_ledger.RunLedger(self.db_path)
            ledger.ensure_run("run-1", repo_path=str(repo1), title="Repo 1")
            ledger.record_task_start("run-1", "T-ACTIVE", "coder", worktree_path=wt_active["worktree_path"])
            ledger.ensure_run("run-2", repo_path=str(repo2), title="Repo 2")

            # list_task_worktrees marks T-ACTIVE as active=True and T-STALE as active=False
            listed = tools.list_task_worktrees(repo_path=str(repo1))
            by_id = {w["task_id"]: w for w in listed["worktrees"]}
            self.assertTrue(by_id["T-ACTIVE"]["active"])
            self.assertFalse(by_id["T-STALE"]["active"])

            stale_path = Path(wt_stale["worktree_path"])
            (stale_path / "README.md").write_text("# Stale worktree change\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "Update README"], cwd=stale_path, check=True)
            default_preview = tools.reclaim_task_worktrees(repo_path=str(repo1), max_age_hours=0.0)
            self.assertEqual(default_preview["candidates"], [])
            self.assertIn(
                ("T-STALE", "unmerged_commits"),
                [(entry["task_id"], entry["reason"]) for entry in default_preview["skipped"]],
            )
            opted_in_preview = tools.reclaim_task_worktrees(
                repo_path=str(repo1), max_age_hours=0.0, include_unmerged=True,
            )
            self.assertEqual([entry["task_id"] for entry in opted_in_preview["candidates"]], ["T-STALE"])
            invalid_opt_in = self._run_cli("reclaim_task_worktrees", {
                "repo_path": str(repo1),
                "max_age_hours": 0.0,
                "include_unmerged": "false",
            })
            self.assertEqual(invalid_opt_in.returncode, 1, invalid_opt_in.stderr)
            self.assertIn("include_unmerged must be a boolean", json.loads(invalid_opt_in.stdout)["error"])
            subprocess.run(["git", "merge", "--ff-only", "orch/T-STALE"], cwd=repo1, check=True)

            # reclaim_task_worktrees(dry_run=False, max_age_hours=0.0) reclaims T-STALE but PROTECTS T-ACTIVE
            reclaimed = tools.reclaim_task_worktrees(
                repo_path=str(repo1),
                max_age_hours=0.0,
                dry_run=False,
            )
            self.assertEqual([r["task_id"] for r in reclaimed["reclaimed"]], ["T-STALE"])
            self.assertTrue(Path(wt_active["worktree_path"]).is_dir())
            self.assertFalse(Path(wt_stale["worktree_path"]).exists())

            # include_ledger_repos=True discovers worktrees across both repo1 and repo2
            all_wt = tools.list_task_worktrees(repo_path=None, include_ledger_repos=True)
            found_ids = {w["task_id"] for w in all_wt["worktrees"]}
            self.assertEqual(found_ids, {"T-ACTIVE", "T-R2"})

    # --- 4. MCP Server registration (22 tools) ---

    def test_mcp_server_registers_22_tools_and_record_gate_param(self) -> None:
        expected_tools = {
            "create_task_worktree",
            "cleanup_task_worktree",
            "list_task_worktrees",
            "reclaim_task_worktrees",
            "verify_git_scope",
            "run_engineering_gate",
            "run_marketing_gate",
            "validate_handoff_manifest",
            "get_postiz_channels",
            "upload_postiz_asset",
            "publish_to_postiz",
            "list_postiz_posts",
            "edit_postiz_post",
            "create_decision_gate",
            "resolve_decision_gate",
            "list_needs_you",
            "list_runs_status",
            "get_engine_health",
            "check_memory_hygiene",
            "quote_untrusted_text",
            "append_memory_note",
            "audit_secret_hygiene",
        }
        self.assertEqual(set(tools.CLI_TOOLS), expected_tools)

        venv_python = Path("~/.claude/company/.venv/bin/python").expanduser()
        probe_python = str(venv_python) if venv_python.is_file() else sys.executable
        probe_code = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(COMPANY_DIR)!r})\n"
            "import mcp_server\n"
            "registered = mcp_server.server._tool_manager.list_tools()\n"
            "out = {t.name: sorted((t.parameters or {}).get('properties', {}).keys()) for t in registered}\n"
            "print(json.dumps(out))\n"
        )
        probe_env = {k: v for k, v in os.environ.items() if k not in ("CREW_WORKER", "CREW_MCP_PROFILE")}
        res = subprocess.run(
            [probe_python, "-B", "-c", probe_code],
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 and "No module named 'mcp'" in res.stderr:
            self.skipTest("mcp package not installed in current Python environment")
        self.assertEqual(res.returncode, 0, res.stderr)
        tool_schemas = json.loads(res.stdout)
        self.assertEqual(len(tool_schemas), 22)
        self.assertEqual(set(tool_schemas.keys()), expected_tools)
        self.assertEqual(tool_schemas["run_marketing_gate"], ["post_path"])
        self.assertIn("record_gate", tool_schemas["publish_to_postiz"])
        self.assertIn("include_unmerged", tool_schemas["reclaim_task_worktrees"])
        self.assertNotIn("notify", tool_schemas["create_decision_gate"])
        # Security: none of the 5 Phase 2 MCP tools may expose arbitrary db_path to MCP clients
        for phase2_tool in (
            "create_decision_gate",
            "resolve_decision_gate",
            "list_needs_you",
            "list_runs_status",
            "get_engine_health",
        ):
            self.assertNotIn(
                "db_path",
                tool_schemas[phase2_tool],
                f"MCP tool {phase2_tool} must not expose db_path",
            )

    def test_resolve_missing_db_no_create_symlink_errors_and_inf_hours_rejected(self) -> None:
        # 1. resolve_decision_gate when DB does not exist returns not_found without creating DB file
        self.assertFalse(self.db_path.exists())
        res_missing = tools.resolve_decision_gate("gate_nope", "approved", db_path=str(self.db_path))
        self.assertEqual(res_missing["status"], "not_found")
        self.assertTrue(res_missing.get("not_found"))
        self.assertFalse(self.db_path.exists(), "resolve_decision_gate must not create empty DB when missing")

        # 2. Dangling symlink DB must return clean error (no traceback, no silent ok)
        dangling = self.tmp / "dangling_ledger.sqlite"
        os.symlink(self.tmp / "nowhere.sqlite", dangling)
        self.assertEqual(tools.resolve_decision_gate("gate_1", "approved", db_path=str(dangling))["status"], "error")
        self.assertEqual(tools.list_needs_you(db_path=str(dangling))["status"], "error")
        self.assertEqual(tools.list_runs_status(db_path=str(dangling))["status"], "error")

        # 3. Non-finite / non-positive hours rejected cleanly in tools.py & bin/crew CLI
        self.assertEqual(tools.get_engine_health(window_hours=float("inf"), db_path=str(self.db_path))["status"], "error")
        self.assertEqual(tools.get_engine_health(window_hours=float("nan"), db_path=str(self.db_path))["status"], "error")
        self.assertEqual(tools.get_engine_health(window_hours=0.0, db_path=str(self.db_path))["status"], "error")
        self.assertEqual(tools.list_needs_you(limit=0, db_path=str(self.db_path))["status"], "error")

        crew_bin = COMPANY_DIR.parent / "bin" / "crew"
        env = {**os.environ, **self.env_patch, "CREW_COMPANY_DIR": str(COMPANY_DIR)}
        env.pop("CREW_WORKER", None)
        for bad_args in (
            ["health", "--hours", "inf", "--json"],
            ["health", "--hours", "nan", "--json"],
            ["health", "--hours", "0", "--json"],
            ["status", "--hours", "inf", "--json"],
            ["needs-you", "--limit", "0", "--json"],
        ):
            proc = subprocess.run(
                [sys.executable, "-B", str(crew_bin), *bad_args],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero for {bad_args}")
            self.assertNotIn("Traceback", proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")

        # Dangling symlink DB in bin/crew CLI must also return clean JSON error without traceback
        bad_env = {**env, "CREW_LEDGER_DB": str(dangling)}
        for sub_args in (
            ["status", "--json"],
            ["needs-you", "--json"],
            ["gate", "resolve", "gate_1", "--decision", "approved", "--json"],
            ["health", "--json"],
        ):
            proc = subprocess.run(
                [sys.executable, "-B", str(crew_bin), *sub_args],
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero for symlink DB on {sub_args}")
            self.assertNotIn("Traceback", proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")


if __name__ == "__main__":
    unittest.main()
