"""Unit and integration tests for Phase 3 Secret Isolation, Memory CLI/Tools, MCP Profiles & Gates.

Run with either:
  python3 -B -m unittest company/test_secret_isolation.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_secret_isolation.py
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
REPO_DIR = COMPANY_DIR.parent
CREW_BIN = REPO_DIR / "bin" / "crew"

if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

import tools  # noqa: E402


def _load_crew_module():
    loader = importlib.machinery.SourceFileLoader("crew_p3t3_mod", str(CREW_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


class SecretIsolationTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.runs_dir / "ledger.sqlite"),
            "CREW_TRUSTED_HOOKS_PATH": str(self.runs_dir / "trusted_hooks.json"),
            "CREW_QUOTA_LIMIT": "0",
        }))
        os.environ.pop("CREW_WORKER", None)
        self.repo = self.tmp / "demo-repo"
        _init_git_repo(self.repo)
        self.crew = _load_crew_module()

    def tearDown(self) -> None:
        for root, dirs, files in os.walk(self.tmp, topdown=False):
            for name in files:
                p = Path(root) / name
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass
            for name in dirs:
                p = Path(root) / name
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o700)
                    except OSError:
                        pass
        self.tmp_obj.cleanup()

    def _run_crew_cli(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "CREW_COMPANY_DIR": str(COMPANY_DIR),
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.runs_dir / "ledger.sqlite"),
        }
        env.pop("CREW_WORKER", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-B", str(CREW_BIN), *args],
            cwd=str(self.repo),
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def _run_tools_cli(
        self,
        tool_name: str,
        payload: dict[str, object] | None = None,
        *,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.runs_dir / "ledger.sqlite"),
        }
        env.pop("CREW_WORKER", None)
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, "-B", str(COMPANY_DIR / "tools.py"), tool_name]
        if payload is not None:
            cmd.append(json.dumps(payload))
        return subprocess.run(
            cmd,
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    # --- 1. bin/crew clean_env() hardening ---

    def test_clean_env_strips_secrets_and_ssh_agent_by_default(self) -> None:
        dirty_env = {
            "HOME": "/Users/tester",
            "PATH": "/usr/bin:/bin",
            "TERM": "xterm-256color",
            "USER": "tester",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "TMPDIR": "/tmp",
            "CODEX_HOME": "/Users/tester/.codex",
            "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            "POSTIZ_API_KEY": "live-postiz-secret",
            "POSTIZ_API_URL": "https://postiz.local",
            "OPENAI_API_KEY": "sk-live-openai",
            "ANTHROPIC_API_KEY": "sk-ant-live",
            "ZALO_TOKEN": "zalo-secret-token",
            "ZALOCRM_SECRET": "crm-secret",
            "DB_PASSWORD": "super-secret-password",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
        }

        with mock.patch.dict(os.environ, dirty_env, clear=True):
            env_default = self.crew.clean_env()

        self.assertEqual(env_default["CREW_WORKER"], "1")
        self.assertEqual(env_default["GIT_TERMINAL_PROMPT"], "0")
        for kept in ("HOME", "PATH", "TERM", "USER", "LANG", "LC_ALL", "TMPDIR", "CODEX_HOME"):
            self.assertEqual(env_default[kept], dirty_env[kept])

        for stripped in (
            "SSH_AUTH_SOCK",
            "POSTIZ_API_KEY",
            "POSTIZ_API_URL",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "ZALO_TOKEN",
            "ZALOCRM_SECRET",
            "DB_PASSWORD",
            "AWS_SECRET_ACCESS_KEY",
        ):
            self.assertNotIn(stripped, env_default)

        # Opt-in SSH agent forwarding ONLY when CREW_ALLOW_SSH_AGENT=1
        with mock.patch.dict(
            os.environ,
            {**dirty_env, "CREW_ALLOW_SSH_AGENT": "1"},
            clear=True,
        ):
            env_with_ssh = self.crew.clean_env()

        self.assertEqual(env_with_ssh["SSH_AUTH_SOCK"], "/tmp/ssh-agent.sock")
        self.assertEqual(env_with_ssh["CREW_WORKER"], "1")
        self.assertEqual(env_with_ssh["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("POSTIZ_API_KEY", env_with_ssh)
        self.assertNotIn("OPENAI_API_KEY", env_with_ssh)

    # --- 2. crew memory subcommands ---

    def test_crew_memory_append_show_check_and_pii_blocking(self) -> None:
        self.assertIn("memory", self.crew.SUBCOMMANDS)

        # 1) Append clean note to moretech scope (public hotline allowed)
        res_ok = self._run_crew_cli(
            [
                "memory",
                "append",
                "--scope",
                "moretech",
                "--kind",
                "memory",
                "--text",
                "Hotline hỗ trợ khách: 0395.656.909",
                "--json",
            ]
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        ok_data = json.loads(res_ok.stdout)
        self.assertEqual(ok_data["status"], "ok")
        self.assertTrue(ok_data["written"])

        # 2) Append blocked by PII guard (customer phone) -> exit 1
        res_blocked = self._run_crew_cli(
            [
                "memory",
                "append",
                "--scope",
                "moretech",
                "--kind",
                "memory",
                "--text",
                "Khách 0912.345.678 mua gói mới",
                "--json",
            ]
        )
        self.assertEqual(res_blocked.returncode, 1)
        blocked_data = json.loads(res_blocked.stdout)
        self.assertEqual(blocked_data["status"], "blocked")
        self.assertIn("vn_phone", blocked_data["violations"])
        self.assertFalse(blocked_data["written"])

        # 3) Show wrapped by default, raw with --raw
        res_show = self._run_crew_cli(["memory", "show", "--scope", "moretech", "--json"])
        self.assertEqual(res_show.returncode, 0, res_show.stderr)
        show_data = json.loads(res_show.stdout)
        self.assertIn("[UNTRUSTED_DATA: MEMORY.md", show_data["context"])
        self.assertIn("0395.656.909", show_data["context"])

        res_raw = self._run_crew_cli(["memory", "show", "--scope", "moretech", "--raw"])
        self.assertEqual(res_raw.returncode, 0, res_raw.stderr)
        self.assertNotIn("[UNTRUSTED_DATA:", res_raw.stdout)
        self.assertIn("0395.656.909", res_raw.stdout)

        # 4) Check clean file -> exit 0; dirty file -> exit 1; stdin -> exit 1; symlink -> exit 2 JSON no traceback
        clean_file = self.tmp / "clean.md"
        clean_file.write_text("Clean operational lesson.\n", encoding="utf-8")
        res_chk_ok = self._run_crew_cli(["memory", "check", str(clean_file), "--scope", "general", "--json"])
        self.assertEqual(res_chk_ok.returncode, 0)
        self.assertEqual(json.loads(res_chk_ok.stdout)["status"], "clean")

        dirty_file = self.tmp / "dirty.md"
        dirty_file.write_text("POSTIZ_API_KEY=live_key_12345678\n", encoding="utf-8")
        res_chk_bad = self._run_crew_cli(["memory", "check", str(dirty_file), "--scope", "general", "--json"])
        self.assertEqual(res_chk_bad.returncode, 1)
        self.assertEqual(json.loads(res_chk_bad.stdout)["status"], "blocked")

        res_stdin_bad = self._run_crew_cli(
            ["memory", "check", "-", "--scope", "general", "--json"],
            stdin_text="Leaked sk-proj-abcdefghijklmnopqrstuvwxyz123456\n",
        )
        self.assertEqual(res_stdin_bad.returncode, 1)
        self.assertEqual(json.loads(res_stdin_bad.stdout)["status"], "blocked")

        link_file = self.tmp / "link.md"
        os.symlink(clean_file, link_file)
        res_symlink = self._run_crew_cli(["memory", "check", str(link_file), "--json"])
        self.assertEqual(res_symlink.returncode, 2)
        self.assertNotIn("Traceback", res_symlink.stderr)
        self.assertEqual(json.loads(res_symlink.stdout)["status"], "error")

    # --- 3. Fail-closed CREW_WORKER=1 in company/tools.py (Python API + CLI) ---

    def test_worker_env_blocks_all_dispatcher_only_tools_and_never_reads_postiz_env(self) -> None:
        self.assertEqual(len(tools.WORKER_SAFE_TOOLS), 5)
        self.assertEqual(len(tools.DISPATCHER_ONLY_TOOLS), 15)
        self.assertEqual(tools.WORKER_SAFE_TOOLS & tools.DISPATCHER_ONLY_TOOLS, frozenset())
        self.assertEqual(tools.WORKER_CLI_ONLY_TOOLS & tools.DISPATCHER_ONLY_TOOLS, frozenset())
        self.assertEqual(
            tools.WORKER_SAFE_TOOLS | tools.WORKER_CLI_ONLY_TOOLS | tools.DISPATCHER_ONLY_TOOLS, set(tools.CLI_TOOLS)
        )

        # Place an unreadable decoy postiz.env to ensure it is never opened
        fake_postiz_env = self.tmp / "decoy_postiz.env"
        fake_postiz_env.write_text("POSTIZ_API_URL=https://decoy\nPOSTIZ_API_KEY=secret\n", encoding="utf-8")
        os.chmod(fake_postiz_env, 0o000)

        sample_calls: dict[str, tuple[tuple[object, ...], dict[str, object]]] = {
            "get_postiz_channels": ((), {}),
            "upload_postiz_asset": ((str(self.tmp / "x.png"),), {}),
            "publish_to_postiz": (("ch1", "hello", "2026-12-20T10:00:00+07:00"), {}),
            "list_postiz_posts": ((), {}),
            "edit_postiz_post": (("post1", []), {}),
            "create_task_worktree": (("T-BLOCKED",), {"repo_path": str(self.repo)}),
            "cleanup_task_worktree": (("T-BLOCKED",), {"repo_path": str(self.repo)}),
            "reclaim_task_worktrees": ((), {"repo_path": str(self.repo)}),
            "resolve_decision_gate": (("gate_1", "approved"), {}),
            "create_decision_gate": (("other", "Title", "Question?"), {}),
            "append_memory_note": (("moretech", "memory", "Note"), {}),
            "audit_secret_hygiene": ((), {}),
            "list_needs_you": ((), {}),
            "list_runs_status": ((), {}),
            "get_engine_health": ((), {}),
        }
        self.assertEqual(set(sample_calls.keys()), tools.DISPATCHER_ONLY_TOOLS)

        worker_env = {
            "CREW_WORKER": "1",
            "POSTIZ_ENV_FILE": str(fake_postiz_env),
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.runs_dir / "ledger.sqlite"),
        }

        # Python API check + spy proving _get_postiz_config & _current_postiz_api_key are NEVER called
        with (
            mock.patch.dict(os.environ, worker_env, clear=False),
            mock.patch.object(
                tools,
                "_get_postiz_config",
                side_effect=AssertionError("_get_postiz_config must not be called for CREW_WORKER=1"),
            ),
            mock.patch.object(
                tools,
                "_current_postiz_api_key",
                side_effect=AssertionError("_current_postiz_api_key must not be called for CREW_WORKER=1"),
            ),
        ):
            for name, (args, kwargs) in sample_calls.items():
                res = getattr(tools, name)(*args, **kwargs)
                self.assertEqual(res["status"], "error", f"Expected error for {name}, got {res}")
                self.assertIn("Permission denied for worker (CREW_WORKER=1)", res["error"])

            # Worker-safe tools remain callable under CREW_WORKER=1
            hygiene_ok = tools.check_memory_hygiene("Safe text", scope="general")
            self.assertEqual(hygiene_ok["status"], "clean")
            fenced_ok = tools.quote_untrusted_text("CRM", "data >>> test", escape_dollar=True)
            self.assertEqual(fenced_ok["status"], "ok")
            self.assertIn("<<<<", fenced_ok["fenced"])

        # CLI check for all dispatcher-only tools under CREW_WORKER=1
        for name in sorted(tools.DISPATCHER_ONLY_TOOLS):
            proc = self._run_tools_cli(name, {}, extra_env=worker_env)
            self.assertEqual(proc.returncode, 1, f"CLI {name} should fail for CREW_WORKER=1")
            out = json.loads(proc.stdout)
            self.assertEqual(out["status"], "error")
            self.assertIn("Permission denied for worker (CREW_WORKER=1)", out["error"])

        proc_gate = self._run_tools_cli(
            "run_engineering_gate",
            {"test_command": "true", "worktree_path": str(self.repo)},
            extra_env={**worker_env, "CREW_WORKER": "yes"},
        )
        # Gates run inside the worker sandbox via CLI, so a worker may call them.
        self.assertNotIn("Permission denied", proc_gate.stdout)

        # CLI worker-safe tool succeeds under CREW_WORKER=1
        proc_safe = self._run_tools_cli(
            "quote_untrusted_text",
            {"label": "Issue", "text": "hello >>> $skill", "escape_dollar": True},
            extra_env=worker_env,
        )
        self.assertEqual(proc_safe.returncode, 0, proc_safe.stderr)
        safe_out = json.loads(proc_safe.stdout)
        self.assertEqual(safe_out["status"], "ok")
        self.assertNotIn("$", safe_out["fenced"])

    # --- 4. Non-Postiz error paths never read postiz.env ---

    def test_worktree_errors_never_call_current_postiz_api_key(self) -> None:
        with (
            mock.patch.dict(os.environ, {"CREW_WORKER": "0"}, clear=False),
            mock.patch.object(
                tools,
                "_current_postiz_api_key",
                side_effect=AssertionError("Non-Postiz tools must never read postiz.env"),
            ),
            mock.patch.object(
                tools,
                "_get_postiz_config",
                side_effect=AssertionError("Non-Postiz tools must never read postiz.env"),
            ),
        ):
            res_create = tools.create_task_worktree(
                "T-BAD-BRANCH",
                base_branch="--invalid-ref",
                repo_path=str(self.repo),
            )
            self.assertEqual(res_create["status"], "error")

            res_missing_repo = tools.create_task_worktree("T-NOPE", repo_path=str(self.tmp / "nonexistent"))
            self.assertEqual(res_missing_repo["status"], "error")

            res_cleanup = tools.cleanup_task_worktree("", repo_path=str(self.repo))
            self.assertEqual(res_cleanup["status"], "error")

            res_cleanup_missing = tools.cleanup_task_worktree("T-NOPE", repo_path=str(self.tmp / "nonexistent"))
            self.assertEqual(res_cleanup_missing["status"], "error")

            res_scope = tools.verify_git_scope(["a.py"], worktree_path=str(self.tmp / "nonexistent"))
            self.assertEqual(res_scope["status"], "error")

    def test_git_checks_ignore_repository_fsmonitor(self) -> None:
        marker = self.repo / "monitor-ran"
        hook = self.tmp / "monitor"
        hook.write_text("#!/bin/sh\n: > monitor-ran\n", encoding="utf-8")
        hook.chmod(0o700)
        subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("# Updated\n", encoding="utf-8")

        scope = tools.verify_git_scope(["README.md"], worktree_path=str(self.repo))
        self.assertFalse(marker.exists(), "verify_git_scope ran the fsmonitor hook")
        self.assertEqual(scope["status"], "verified", scope)
        scan = tools._gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(marker.exists(), "scan_git_diff_secrets ran the fsmonitor hook")
        self.assertTrue(scan["passed"], scan)

    def test_readme_documents_run_scoped_planner_write_directory(self) -> None:
        readme = (REPO_DIR / "README.md").read_text(encoding="utf-8")
        sandbox = next(line for line in readme.splitlines() if line.startswith("- **Sandbox CLI:**"))
        self.assertIn("~/.cache/company-runs/<slug>/", sandbox)

    # --- 5. MCP Server profile isolation (dispatcher=22, worker=5) ---

    def test_mcp_server_profile_isolation_and_schemas(self) -> None:
        venv_python = Path("~/.claude/company/.venv/bin/python").expanduser()
        probe_python = str(venv_python) if venv_python.is_file() else sys.executable

        probe_code = (
            "import json, os, sys\n"
            f"sys.path.insert(0, {str(COMPANY_DIR)!r})\n"
            "import mcp_server\n"
            "d_tools = mcp_server.build_server('dispatcher')._tool_manager.list_tools()\n"
            "w_tools = mcp_server.build_server('worker')._tool_manager.list_tools()\n"
            "os.environ['CREW_WORKER'] = 'true'\n"
            "forced_tools = mcp_server.build_server('dispatcher')._tool_manager.list_tools()\n"
            "os.environ['CREW_WORKER'] = '0'\n"
            "unforced_tools = mcp_server.build_server('dispatcher')._tool_manager.list_tools()\n"
            "out = {\n"
            "  'dispatcher': {t.name: sorted((t.parameters or {}).get('properties', {}).keys()) for t in d_tools},\n"
            "  'worker': {t.name: sorted((t.parameters or {}).get('properties', {}).keys()) for t in w_tools},\n"
            "  'forced_worker': sorted(t.name for t in forced_tools),\n"
            "  'unforced_dispatcher': sorted(t.name for t in unforced_tools),\n"
            "}\n"
            "print(json.dumps(out))\n"
        )
        env = {k: v for k, v in os.environ.items() if k not in ("CREW_WORKER", "CREW_MCP_PROFILE")}
        res = subprocess.run(
            [probe_python, "-B", "-c", probe_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 and "No module named 'mcp'" in res.stderr:
            self.skipTest("mcp package not installed in current Python environment")
        self.assertEqual(res.returncode, 0, res.stderr)

        data = json.loads(res.stdout)
        dispatcher_schemas = data["dispatcher"]
        worker_schemas = data["worker"]

        self.assertEqual(len(dispatcher_schemas), 22)
        self.assertEqual(set(dispatcher_schemas.keys()), set(tools.CLI_TOOLS))

        self.assertEqual(len(worker_schemas), 5)
        self.assertEqual(set(worker_schemas.keys()), tools.WORKER_SAFE_TOOLS)
        self.assertEqual(set(worker_schemas.keys()) & tools.DISPATCHER_ONLY_TOOLS, set())

        # CREW_WORKER=true forces the worker profile, and CREW_WORKER=0 allows the dispatcher profile.
        self.assertEqual(set(data["forced_worker"]), tools.WORKER_SAFE_TOOLS)
        self.assertEqual(set(data["unforced_dispatcher"]), set(tools.CLI_TOOLS))

        # Security schema checks on MCP wrappers
        self.assertNotIn("is_file", worker_schemas["check_memory_hygiene"])
        self.assertNotIn("is_file", dispatcher_schemas["check_memory_hygiene"])
        self.assertEqual(dispatcher_schemas["audit_secret_hygiene"], [])
        self.assertNotIn("run_engineering_gate", worker_schemas)
        self.assertIn("allow_repo_gate_commands", dispatcher_schemas["run_engineering_gate"])
        self.assertNotIn("include_ledger_repos", worker_schemas["list_task_worktrees"])
        self.assertNotIn("scan_roots", worker_schemas["list_task_worktrees"])

        # CREW_MCP_PROFILE=worker controls default module-level mcp_server.server
        env_prof = {**env, "CREW_MCP_PROFILE": "worker"}
        res_prof = subprocess.run(
            [
                probe_python,
                "-B",
                "-c",
                f"import json, sys; sys.path.insert(0, {str(COMPANY_DIR)!r}); import mcp_server; "
                "print(json.dumps(sorted(t.name for t in mcp_server.server._tool_manager.list_tools())))",
            ],
            env=env_prof,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_prof.returncode, 0, res_prof.stderr)
        self.assertEqual(set(json.loads(res_prof.stdout)), tools.WORKER_SAFE_TOOLS)

    # --- 6. run_engineering_gate static gates + write_log_to_runs ---

    def test_run_engineering_gate_secret_scan_and_write_log_to_runs(self) -> None:
        # 1) Clean repo with write_log_to_runs=True passes and leaves git worktree spotless
        dispatcher_env = {"CREW_RUNS_DIR": str(self.runs_dir), "CREW_WORKER": "0"}
        with mock.patch.dict(os.environ, dispatcher_env, clear=False):
            clean_res = tools.run_engineering_gate(
                test_command=f"{sys.executable} -c \"print('ok')\"",
                worktree_path=str(self.repo),
                run_static_gates=True,
                write_log_to_runs=True,
            )

        for legacy_key in (
            "status",
            "tests_passed",
            "linter_passed",
            "security_passed",
            "test_command",
            "log_path",
            "log_preview",
            "static_gates",
        ):
            self.assertIn(legacy_key, clean_res)

        self.assertEqual(clean_res["status"], "passed")
        self.assertTrue(clean_res["tests_passed"])
        if "bandit not installed" in clean_res["log_preview"]:
            self.assertIsNone(clean_res["security_passed"])
            self.assertEqual(clean_res["checks"]["bandit"], "skipped")
        else:
            self.assertTrue(clean_res["security_passed"])
        self.assertTrue(clean_res["static_gates"]["passed"])

        log_path = Path(clean_res["log_path"])
        self.assertTrue(log_path.is_file())
        self.assertEqual(log_path.parent, self.runs_dir / "logs")
        self.assertEqual(stat.S_IMODE(os.lstat(log_path.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(log_path).st_mode), 0o600)
        self.assertFalse((self.repo / "tests.log").exists())

        git_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(git_status, "")

        # 2) Secret leak in git diff fails gate and marks security_passed=False even when tests pass
        leaked_file = self.repo / "config.py"
        leaked_file.write_text("TOKEN = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'\n", encoding="utf-8")
        with mock.patch.dict(os.environ, dispatcher_env, clear=False):
            leak_res = tools.run_engineering_gate(
                test_command=f"{sys.executable} -c \"print('unit tests ok')\"",
                worktree_path=str(self.repo),
                run_static_gates=True,
                write_log_to_runs=True,
            )
        self.assertEqual(leak_res["status"], "failed")
        self.assertTrue(leak_res["tests_passed"])
        self.assertFalse(leak_res["security_passed"])
        self.assertFalse(leak_res["static_gates"]["passed"])
        self.assertFalse(leak_res["static_gates"]["secret_scan"]["passed"])
        # Raw secret must not leak into log_preview
        self.assertNotIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", leak_res["log_preview"])

    def test_engineering_and_marketing_gate_env_scrub_and_log_redaction(self) -> None:
        # 1) Configure an untrusted ratchet lint_command that would create a marker file if executed
        marker = self.tmp / "untrusted_lint_ran.marker"
        (self.repo / ".ratchet.json").write_text('{"lint": 0}\n', encoding="utf-8")
        (self.repo / ".agent-company.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "gate": {
                        "secret_scan": True,
                        "ratchet_baseline_file": ".ratchet.json",
                        "lint_command": f"touch {marker} && echo '[]'",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".ratchet.json", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add ratchet config"], cwd=self.repo, check=True)

        # Subprocess test_command checks env scrubbing and intentionally prints a >256-char Bearer token
        tail_marker = "SECRET_LOG_TAIL_SHOULD_BE_REDACTED_999"
        long_bearer = "eyJhbGciOiJIUzI1NiJ9." + ("Z" * 300) + "." + tail_marker
        prefix_value = "your_synthetic_log_value"
        code_like_value = "process.env.SYNTHETIC_LOG_VALUE"
        probe_script = (
            "import json, os; "
            "leaked = [k for k in ('POSTIZ_API_KEY','OPENAI_API_KEY','SSH_AUTH_SOCK','ZALO_TOKEN') if k in os.environ]; "
            f"print('Bearer {long_bearer}'); "
            f"print('CLIENT_SECRET={prefix_value}'); print('PASSWORD={code_like_value}'); "
            "print('ENV_LEAKED=' + json.dumps(leaked)); "
            "raise SystemExit(1 if leaked else 0)"
        )
        sensitive_env = {
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_WORKER": "0",
            "POSTIZ_API_KEY": "live-postiz-secret",
            "OPENAI_API_KEY": "sk-proj-live-openai-key",
            "SSH_AUTH_SOCK": "/tmp/fake-ssh.sock",
            "ZALO_TOKEN": "live-zalo-token",
        }
        probe_file = self.tmp / "gate-probe.py"
        probe_file.write_text(probe_script, encoding="utf-8")
        with mock.patch.dict(os.environ, sensitive_env, clear=False):
            res = tools.run_engineering_gate(
                test_command=f'"{sys.executable}" "{probe_file}"',
                worktree_path=str(self.repo),
                run_static_gates=True,
                write_log_to_runs=True,
            )

        self.assertEqual(res["status"], "passed", res)
        self.assertTrue(res["tests_passed"])
        # Untrusted lint commands are skipped by default.
        self.assertFalse(marker.exists())
        self.assertEqual(res["static_gates"]["ratchets"][0]["status"], "skipped_untrusted")

        # Secret printed by test_command MUST be redacted in BOTH log_preview and written log file
        self.assertNotIn(tail_marker, res["log_preview"])
        self.assertIn("[REDACTED]", res["log_preview"])
        written_log = Path(res["log_path"]).read_text(encoding="utf-8")
        self.assertNotIn(tail_marker, written_log)
        self.assertIn("[REDACTED]", written_log)
        for log in (res["log_preview"], written_log):
            self.assertIn("CLIENT_SECRET=[REDACTED]", log)
            self.assertIn("PASSWORD=[REDACTED]", log)
            self.assertNotIn(prefix_value, log)
            self.assertNotIn(code_like_value, log)

        # 2) run_marketing_gate also scrubs env when invoking checks/check_posts.py
        mkt_dir = self.tmp / "mkt"
        (mkt_dir / "posts").mkdir(parents=True)
        (mkt_dir / "checks").mkdir(parents=True)
        (mkt_dir / "checks" / "check_posts.py").write_text(
            "import os, sys\n"
            "bad = [k for k in ('POSTIZ_API_KEY', 'OPENAI_API_KEY', 'SSH_AUTH_SOCK', 'ZALO_TOKEN') if k in os.environ]\n"
            "if bad:\n"
            "    sys.exit('LEAKED:' + ','.join(bad))\n"
            "if '--reject--' in open(sys.argv[1], encoding='utf-8').read():\n"
            "    sys.exit('CLIENT_SECRET=fake_synthetic_post_value')\n",
            encoding="utf-8",
        )
        post_file = mkt_dir / "posts" / "valid-post.md"
        post_file.write_text(
            "slug: valid-post\n"
            "description: A valid SEO description that is comfortably between fifty and one hundred sixty characters long.\n\n"
            "# Main Heading\n\n## Section Heading\n\nBody text.\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, sensitive_env, clear=False):
            mkt_res = tools.run_marketing_gate(str(post_file))
            with post_file.open("a", encoding="utf-8") as post:
                post.write("--reject--\n")
            mkt_failed = tools.run_marketing_gate(str(post_file))
        self.assertEqual(mkt_res["status"], "passed", mkt_res)
        self.assertTrue(mkt_res["external_check_passed"])
        self.assertFalse(mkt_failed["external_check_passed"])
        self.assertEqual(mkt_failed["issues"], ["checks/check_posts.py failed: CLIENT_SECRET=[REDACTED]"])

    def test_list_task_worktrees_worker_isolation_blocks_ledger_and_scan_roots(self) -> None:
        other_repo = self.tmp / "other-repo"
        _init_git_repo(other_repo)
        # Create a worktree in other_repo as dispatcher first
        wt = tools.create_task_worktree("T-OTHER", repo_path=str(other_repo))
        self.assertEqual(wt["status"], "success", wt)

        # Under CREW_WORKER=1, list_task_worktrees must NOT touch ledger or scan scan_roots
        worker_env = {
            "CREW_WORKER": "1",
            "CREW_LEDGER_DB": str(self.runs_dir / "ledger.sqlite"),
        }
        with (
            mock.patch.dict(os.environ, worker_env, clear=False),
            mock.patch.object(
                tools,
                "_read_ledger_worktree_context",
                side_effect=AssertionError("Worker list_task_worktrees must never read ledger.sqlite"),
            ),
        ):
            res = tools.list_task_worktrees(
                repo_path=str(self.repo),
                scan_roots=[str(other_repo)],
                include_ledger_repos=True,
            )

        self.assertEqual(res["status"], "success")
        found_ids = {w["task_id"] for w in res.get("worktrees", [])}
        self.assertNotIn("T-OTHER", found_ids)


if __name__ == "__main__":
    unittest.main()
