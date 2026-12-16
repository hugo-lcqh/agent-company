"""Phase 1 integration and boundary tests across company/tools.py and company/lib/worktree_ops.py.

Run with either:
  python3 -B -m unittest company/test_phase1_worktrees.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_phase1_worktrees.py
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
COMPANY_DIR = REPO_DIR / "company"
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

import tools  # noqa: E402
from lib import worktree_ops  # noqa: E402


def _init_git_repo(repo: Path, branch: str = "main") -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "qa@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "QA Tester"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Phase 1 Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo, check=True)
    return repo


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


class Phase1WorktreesTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.repo = self.tmp / "repo"
        self.trust_store = self.tmp / "runs" / "trusted_hooks.json"
        self.env_guard = mock.patch.dict(
            os.environ,
            {
                "CREW_TRUSTED_HOOKS_PATH": str(self.trust_store),
                "CREW_RUNS_DIR": str(self.tmp / "runs"),
                "CREW_LEDGER_DB": str(self.tmp / "runs" / "ledger.sqlite"),
                "CREW_WORKER": "0",
            },
        )
        self.env_guard.start()
        worktree_ops.clear_apfs_cache()

    def tearDown(self) -> None:
        worktree_ops.clear_apfs_cache()
        self.env_guard.stop()
        self.tmp_obj.cleanup()

    def _run_tools_cli(
        self,
        tool_name: str,
        payload: dict | None = None,
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        tools_script: Path | None = None,
    ) -> tuple[int, dict]:
        script = tools_script or (COMPANY_DIR / "tools.py")
        cmd = [sys.executable, "-B", str(script), tool_name]
        if payload is not None:
            cmd.append(json.dumps(payload))
        env = dict(os.environ)
        env["CREW_TRUSTED_HOOKS_PATH"] = str(self.trust_store)
        env["CREW_RUNS_DIR"] = str(self.tmp / "runs")
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            cmd,
            cwd=str(cwd or REPO_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, parsed

    def test_01_worktreeinclude_security_boundaries_and_filtering(self) -> None:
        _init_git_repo(self.repo)

        outside_secret = self.tmp / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "leak.env").write_text("SECRET_DIR=1\n", encoding="utf-8")

        (self.repo / ".gitignore").write_text(
            ".env\n"
            "tracked_forced.env\n"
            "tệp_bí_mật_🧪.env\n"
            "ext_file_link\n"
            "ext_dir_link\n"
            "chain_a\n"
            "dangling_ext\n"
            "mid_escape/\n"
            "sneaky_git\n"
            "sneaky_gitdir/\n"
            ".cache/\n"
            "shared_sub/\n"
            "tracked_parent/ignored_child.txt\n"
            "ignored_dir/\n",
            encoding="utf-8",
        )
        (self.repo / "tracked.txt").write_text("HEAD_TRACKED\n", encoding="utf-8")
        (self.repo / "tracked_forced.env").write_text("HEAD_FORCED\n", encoding="utf-8")
        (self.repo / "tracked_parent").mkdir()
        (self.repo / "tracked_parent" / "keep.txt").write_text("KEEP_PARENT_TRACKED\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore", "tracked.txt", "tracked_parent/keep.txt")
        _git(self.repo, "add", "-f", "tracked_forced.env")
        _git(self.repo, "commit", "-q", "-m", "tracked baseline")

        # Dirty tracked files in primary checkout must NOT overwrite worktree HEAD files.
        (self.repo / "tracked.txt").write_text("PRIMARY_LOCAL_EDIT\n", encoding="utf-8")
        (self.repo / "tracked_forced.env").write_text("PRIMARY_FORCED_EDIT\n", encoding="utf-8")
        (self.repo / "untracked_not_ignored.txt").write_text("SHOULD_NOT_COPY\n", encoding="utf-8")

        # Valid gitignored files/dirs (including Unicode name and nested dir under tracked parent)
        (self.repo / ".env").write_text("MODE=qa\n", encoding="utf-8")
        (self.repo / "tệp_bí_mật_🧪.env").write_text("UNICODE_OK=1\n", encoding="utf-8")
        (self.repo / "tracked_parent" / "ignored_child.txt").write_text("CHILD_COPIED\n", encoding="utf-8")
        (self.repo / "ignored_dir").mkdir()
        (self.repo / "ignored_dir" / "nested.txt").write_text("NESTED=1\n", encoding="utf-8")
        (self.repo / "ignored_dir" / "nested_ext_sym").symlink_to(outside_secret)

        # Symlink escape vectors
        (self.repo / "ext_file_link").symlink_to(outside_secret)
        (self.repo / "ext_dir_link").symlink_to(outside_dir)
        (self.repo / "chain_b").symlink_to(outside_secret)
        (self.repo / "chain_a").symlink_to("chain_b")
        (self.repo / "dangling_ext").symlink_to(self.tmp / "does_not_exist_outside")
        (self.repo / "mid_escape").symlink_to(outside_dir)
        (self.repo / "sneaky_git").symlink_to(".git/config")
        (self.repo / "sneaky_gitdir").symlink_to(".git")

        # shared_directories runs before .worktreeinclude and must not be overwritten
        (self.repo / ".cache").mkdir()
        (self.repo / ".cache" / "shared.bin").write_text("SHARED_PRIMARY\n", encoding="utf-8")
        (self.repo / "shared_sub").mkdir()
        (self.repo / "shared_sub" / "extra.txt").write_text("EXTRA\n", encoding="utf-8")
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "worktree": {"shared_directories": [".cache", "shared_sub"]}}),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "add shared dirs")

        (self.repo / ".worktreeinclude").write_text(
            "# Security & pattern filter check\n"
            "../outside\n"
            "./../outside\n"
            "/etc/passwd\n"
            "\\etc\\passwd\n"
            "C:\\Windows\\win.ini\n"
            "D:secret.txt\n"
            ".git/config\n"
            "sub/.GIT/hooks\n"
            "a/../b\n"
            "a/./b\n"
            "*.env\n"
            "a?\n"
            "!foo\n"
            "!*.env\n"
            "ext_file_link\n"
            "ext_dir_link\n"
            "chain_a\n"
            "dangling_ext\n"
            "mid_escape/leak.env\n"
            "sneaky_git\n"
            "sneaky_gitdir/config\n"
            "tracked.txt\n"
            "tracked_forced.env\n"
            "untracked_not_ignored.txt\n"
            ".cache\n"
            "shared_sub/extra.txt\n"
            ".env\n"
            "tệp_bí_mật_🧪.env\n"
            "tracked_parent/ignored_child.txt\n"
            "ignored_dir\n",
            encoding="utf-8",
        )

        res = tools.create_task_worktree("P1-SEC-FACADE", base_branch="main", repo_path=str(self.repo))
        self.assertEqual(res["status"], "success", res)
        wt = Path(res["worktree_path"])

        # Valid gitignored entries copied cleanly
        self.assertEqual((wt / ".env").read_text(encoding="utf-8"), "MODE=qa\n")
        self.assertEqual((wt / "tệp_bí_mật_🧪.env").read_text(encoding="utf-8"), "UNICODE_OK=1\n")
        self.assertEqual((wt / "tracked_parent" / "keep.txt").read_text(encoding="utf-8"), "KEEP_PARENT_TRACKED\n")
        self.assertEqual((wt / "tracked_parent" / "ignored_child.txt").read_text(encoding="utf-8"), "CHILD_COPIED\n")
        self.assertEqual((wt / "ignored_dir" / "nested.txt").read_text(encoding="utf-8"), "NESTED=1\n")
        self.assertTrue((wt / "ignored_dir" / "nested_ext_sym").is_symlink())

        # Tracked & non-ignored files untouched
        self.assertEqual((wt / "tracked.txt").read_text(encoding="utf-8"), "HEAD_TRACKED\n")
        self.assertEqual((wt / "tracked_forced.env").read_text(encoding="utf-8"), "HEAD_FORCED\n")
        self.assertFalse(os.path.lexists(wt / "untracked_not_ignored.txt"))

        # shared_directories ran first & preserved as symlink (not overwritten by .worktreeinclude)
        self.assertTrue((wt / ".cache").is_symlink())
        self.assertTrue((wt / "shared_sub").is_symlink())
        self.assertEqual(sorted(res["shared_directories"]), [".cache", "shared_sub"])
        copied_paths = {item["path"] for item in res["included_paths"]}
        self.assertNotIn(".cache", copied_paths)
        self.assertNotIn("shared_sub/extra.txt", copied_paths)

        # No escape artifact ever created in worktree
        for forbidden in (
            "ext_file_link",
            "ext_dir_link",
            "chain_a",
            "dangling_ext",
            "mid_escape",
            "sneaky_git",
            "sneaky_gitdir",
        ):
            self.assertFalse(os.path.lexists(wt / forbidden), f"Escape leaked into worktree: {forbidden}")
            self.assertTrue(any(forbidden in w for w in res["warnings"]), f"Missing warning for {forbidden}")

        # Verify warnings emitted for unsafe paths and glob/negation patterns
        warnings_text = "\n".join(res["warnings"])
        for bad_entry in ("../outside", "/etc/passwd", "C:\\Windows\\win.ini", ".git/config", "a/../b", "*.env", "a?", "!foo"):
            self.assertIn(bad_entry, warnings_text)

        # Direct apply_worktreeinclude also never overwrites existing destination file
        (wt / ".env").write_text("ALREADY_MODIFIED\n", encoding="utf-8")
        reapply = worktree_ops.apply_worktreeinclude(self.repo, wt)
        self.assertEqual((wt / ".env").read_text(encoding="utf-8"), "ALREADY_MODIFIED\n")
        self.assertIn({"path": ".env", "reason": "destination_exists"}, reapply["skipped"])

        # .worktreeinclude line-count boundary: 1,000 + comments allowed; 1,005 truncated with warning
        lines_1000 = ["# comment", ""] + [f"f_{i}.env" for i in range(1000)]
        (self.repo / ".worktreeinclude").write_text("\n".join(lines_1000) + "\n", encoding="utf-8")
        p_exact, w_exact = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(len(p_exact), 1000)
        self.assertEqual(w_exact, [])

        lines_1005 = [f"f_{i}.env" for i in range(1005)]
        (self.repo / ".worktreeinclude").write_text("\n".join(lines_1005) + "\n", encoding="utf-8")
        p_over, w_over = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(len(p_over), 1000)
        self.assertTrue(any("1000" in w for w in w_over))

        # .worktreeinclude size boundary: 262,144 bytes ok, 262,145 bytes rejected
        exact_payload = b"a\n" * (worktree_ops.MAX_WORKTREEINCLUDE_BYTES // 2)
        self.assertEqual(len(exact_payload), worktree_ops.MAX_WORKTREEINCLUDE_BYTES)
        (self.repo / ".worktreeinclude").write_bytes(exact_payload)
        p_size_ok, w_size_ok = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(p_size_ok, ["a"])
        self.assertEqual(w_size_ok, [])

        (self.repo / ".worktreeinclude").write_bytes(exact_payload + b"#")
        p_size_bad, w_size_bad = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(p_size_bad, [])
        self.assertTrue(any("exceeds maximum size" in w for w in w_size_bad))

        # .worktreeinclude as symlink (even internal) rejected
        (self.repo / "inc_target.txt").write_text(".env\n", encoding="utf-8")
        (self.repo / ".worktreeinclude").unlink()
        (self.repo / ".worktreeinclude").symlink_to("inc_target.txt")
        rc_cli, cli_res = self._run_tools_cli(
            "create_task_worktree",
            {"task_id": "P1-SYM-INC", "repo_path": str(self.repo)},
        )
        self.assertEqual(rc_cli, 0, cli_res)
        self.assertTrue(any("symlink" in w.lower() for w in cli_res["warnings"]))
        self.assertFalse(os.path.lexists(Path(cli_res["worktree_path"]) / ".env"))

    def test_02_apfs_clone_and_shutil_fallback_with_copy_budget(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text("big.bin\nsmall.txt\ncache_dir/\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-q", "-m", "gitignore")

        (self.repo / "big.bin").write_bytes(b"A" * 16_384)
        (self.repo / "small.txt").write_bytes(b"tiny")
        (self.repo / "cache_dir").mkdir()
        (self.repo / "cache_dir" / "one.bin").write_bytes(b"B" * 8_192)
        (self.repo / "cache_dir" / "two.bin").write_bytes(b"C" * 512)
        (self.repo / ".worktreeinclude").write_text("big.bin\ncache_dir\nsmall.txt\n", encoding="utf-8")

        # 1. On real macOS APFS: byte budget = 0 MB still succeeds via cp -c and charges 0 bytes
        if sys.platform == "darwin" and worktree_ops.is_apfs_volume(self.repo):
            (self.repo / ".agent-company.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "worktree": {"include_copy_budget_mb": 0, "include_max_entries": 50},
                    }
                ),
                encoding="utf-8",
            )
            _git(self.repo, "add", ".agent-company.json")
            _git(self.repo, "commit", "-q", "-m", "zero byte budget on apfs")

            apfs_res = tools.create_task_worktree("P1-APFS", repo_path=str(self.repo))
            self.assertEqual(apfs_res["status"], "success", apfs_res)
            by_path = {item["path"]: item for item in apfs_res["included_paths"]}
            self.assertEqual(by_path["big.bin"]["method"], "apfs_clone")
            self.assertEqual(by_path["cache_dir"]["method"], "apfs_clone")
            self.assertEqual(by_path["small.txt"]["method"], "apfs_clone")
            self.assertEqual(apfs_res["copy_budget"]["used_bytes"], 0)
            self.assertEqual(by_path["big.bin"]["bytes"], 0)
            self.assertEqual(by_path["big.bin"]["measured_bytes"], 16_384)

            # Verify APFS clone is independent CoW (mutating worktree copy does not alter primary)
            wt_apfs = Path(apfs_res["worktree_path"])
            (wt_apfs / "big.bin").write_bytes(b"MODIFIED")
            self.assertEqual((self.repo / "big.bin").read_bytes(), b"A" * 16_384)

            # Entry limit is STILL enforced under APFS clone
            (self.repo / ".agent-company.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "worktree": {"include_copy_budget_mb": 2048, "include_max_entries": 2},
                    }
                ),
                encoding="utf-8",
            )
            _git(self.repo, "add", ".agent-company.json")
            _git(self.repo, "commit", "-q", "-m", "tight entry cap")
            cap_res = tools.create_task_worktree("P1-APFS-CAP", repo_path=str(self.repo))
            self.assertEqual(cap_res["status"], "success", cap_res)
            self.assertEqual([c["path"] for c in cap_res["included_paths"]], ["big.bin", "small.txt"])
            self.assertFalse((Path(cap_res["worktree_path"]) / "cache_dir").exists())
            self.assertTrue(any("entry budget" in w for w in cap_res["warnings"]))

        # 2. Cross-volume simulation (different st_dev) forces real shutil fallback & enforces byte budget
        real_stat = os.stat
        other_vol_dir = self.tmp / "other_vol"
        other_vol_dir.mkdir()
        wt_parent_prefix = str(other_vol_dir)

        def cross_device_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if str(path).startswith(wt_parent_prefix):
                vals = list(st)
                vals[stat.ST_DEV] = st.st_dev + 999
                return os.stat_result(vals)
            return st

        wt_cross = other_vol_dir / "wt"
        wt_cross.mkdir()
        cross_budget = worktree_ops.WorktreeCopyBudget(max_bytes=10_000, max_entries=50)
        with mock.patch.object(worktree_ops.os, "stat", side_effect=cross_device_stat):
            cross_res = worktree_ops.apply_worktreeinclude(self.repo, wt_cross, budget=cross_budget)

        cross_map = {item["path"]: item for item in cross_res["copied"]}
        self.assertNotIn("big.bin", cross_map)  # 16,384 > 10,000
        self.assertEqual(cross_map["cache_dir"]["method"], "copy")
        self.assertEqual(cross_map["small.txt"]["method"], "copy")
        self.assertEqual(cross_budget.used_bytes, 8_704 + 4)
        self.assertTrue(any("byte budget" in w and "big.bin" in w for w in cross_res["warnings"]))
        self.assertFalse((wt_cross / "big.bin").exists())
        self.assertEqual((wt_cross / "cache_dir" / "one.bin").read_bytes(), b"B" * 8_192)

        # 3. Non-APFS (sys.platform='linux') via tools.create_task_worktree enforces include_copy_budget_mb
        (self.repo / ".agent-company.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "worktree": {"include_copy_budget_mb": 0.001, "include_max_entries": 50},
                }
            ),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "tiny fallback budget")

        with mock.patch.object(worktree_ops.sys, "platform", "linux"):
            fb_res = tools.create_task_worktree("P1-NONAPFS", repo_path=str(self.repo))
        self.assertEqual(fb_res["status"], "success", fb_res)
        fb_copied = {item["path"]: item for item in fb_res["included_paths"]}
        self.assertEqual(list(fb_copied.keys()), ["small.txt"])
        self.assertEqual(fb_copied["small.txt"]["method"], "copy")
        self.assertEqual(fb_res["copy_budget"]["used_bytes"], 4)
        self.assertTrue(any("byte budget" in w and "big.bin" in w for w in fb_res["warnings"]))
        self.assertTrue(any("byte budget" in w and "cache_dir" in w for w in fb_res["warnings"]))
        wt_fb = Path(fb_res["worktree_path"])
        self.assertFalse((wt_fb / "big.bin").exists())
        self.assertFalse((wt_fb / "cache_dir").exists())
        self.assertEqual((wt_fb / "small.txt").read_bytes(), b"tiny")

        # 4. Real cp -c failure fallback to shutil
        wt_cp_err = self.tmp / "wt_cp_err"
        wt_cp_err.mkdir()
        real_sub_run = subprocess.run

        def fail_cp_only(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "/bin/cp":
                return subprocess.CompletedProcess(cmd, 1, "", "cp: operation not supported")
            return real_sub_run(cmd, *args, **kwargs)

        err_budget = worktree_ops.WorktreeCopyBudget(max_bytes=50_000, max_entries=50)
        with (
            mock.patch.object(worktree_ops.sys, "platform", "darwin"),
            mock.patch.object(worktree_ops, "is_apfs_volume", return_value=True),
            mock.patch.object(worktree_ops.subprocess, "run", side_effect=fail_cp_only),
        ):
            cp_err_res = worktree_ops.apply_worktreeinclude(self.repo, wt_cp_err, budget=err_budget)
        self.assertEqual({c["method"] for c in cp_err_res["copied"]}, {"copy"})
        self.assertEqual(err_budget.used_bytes, 16_384 + 8_704 + 4)

    def test_03_agent_company_json_and_shared_directories(self) -> None:
        _init_git_repo(self.repo)
        cfg_path = self.repo / ".agent-company.json"

        # 1. Duplicate JSON keys (top-level and nested) rejected by load_repo_config, facade, and CLI
        for bad_json in (
            '{"version": 1, "version": 1}',
            '{"version": 1, "worktree": {"shared_directories": [], "shared_directories": [".cache"]}}',
            '{"version": 1, "scripts": {"setup": "echo 1", "setup": "echo 2"}}',
            '{"version": 1, "gate": {"secret_scan": true, "secret_scan": false}}',
        ):
            cfg_path.write_text(bad_json, encoding="utf-8")
            with self.assertRaises(worktree_ops.RepoConfigError):
                worktree_ops.load_repo_config(self.repo)
            res = tools.create_task_worktree("P1-DUP", repo_path=str(self.repo))
            self.assertEqual(res["status"], "error")
            self.assertIn("Duplicate JSON key", res["error"])
            rc, cli_out = self._run_tools_cli(
                "create_task_worktree",
                {"task_id": "P1-DUP-CLI", "repo_path": str(self.repo)},
            )
            self.assertEqual(rc, 1)
            self.assertEqual(cli_out["status"], "error")

        # 2. Symlink .agent-company.json rejected
        real_cfg = self.tmp / "real_agent_company.json"
        real_cfg.write_text('{"version": 1}', encoding="utf-8")
        cfg_path.unlink()
        cfg_path.symlink_to(real_cfg)
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)
        sym_res = tools.create_task_worktree("P1-SYMCFG", repo_path=str(self.repo))
        self.assertEqual(sym_res["status"], "error")
        self.assertIn("symlink", sym_res["error"].lower())
        cfg_path.unlink()

        # Rejects invalid numeric/boolean types and negative budget/entry limits
        for bad_schema in (
            {"version": True},
            {"version": 2},
            {"version": 1, "worktree": {"include_copy_budget_mb": -1}},
            {"version": 1, "worktree": {"include_copy_budget_mb": True}},
            {"version": 1, "worktree": {"include_max_entries": -5}},
            {"version": 1, "worktree": {"include_max_entries": False}},
            {"version": 1, "scripts": {"setup": 123}},
        ):
            cfg_path.write_text(json.dumps(bad_schema), encoding="utf-8")
            with self.assertRaises(worktree_ops.RepoConfigError):
                worktree_ops.load_repo_config(self.repo)

        # 3. Size boundary: exact 262,144 bytes ok, 262,145 bytes rejected
        prefix = '{"version":1,"scripts":{"setup":"'
        suffix = '"}}'
        pad_len = worktree_ops.MAX_CONFIG_BYTES - len(prefix) - len(suffix)
        cfg_path.write_text(prefix + ("x" * pad_len) + suffix, encoding="utf-8")
        self.assertEqual(cfg_path.stat().st_size, worktree_ops.MAX_CONFIG_BYTES)
        ok_cfg = worktree_ops.load_repo_config(self.repo)
        self.assertTrue(ok_cfg["exists"])

        cfg_path.write_text(prefix + ("x" * (pad_len + 1)) + suffix, encoding="utf-8")
        self.assertEqual(cfg_path.stat().st_size, worktree_ops.MAX_CONFIG_BYTES + 1)
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)
        big_res = tools.create_task_worktree("P1-BIGCFG", repo_path=str(self.repo))
        self.assertEqual(big_res["status"], "error")
        self.assertIn("exceeds maximum size", big_res["error"])

        # 4. shared_directories trust boundaries & safe cleanup
        (self.repo / ".gitignore").write_text(
            ".cache/\n"
            "node_modules/.cache/\n"
            "forced_dir/\n"
            "ext_sym\n"
            "int_sym\n"
            "mid_sym/\n"
            "ignored_file.txt\n",
            encoding="utf-8",
        )
        (self.repo / "tracked_dir").mkdir()
        (self.repo / "tracked_dir" / "t.txt").write_text("tracked\n", encoding="utf-8")
        (self.repo / "forced_dir").mkdir()
        (self.repo / "forced_dir" / "f.txt").write_text("forced\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore", "tracked_dir/t.txt")
        _git(self.repo, "add", "-f", "forced_dir/f.txt")
        _git(self.repo, "commit", "-q", "-m", "shared dirs baseline")

        # Real gitignored dirs (top-level & nested)
        cache_dir = self.repo / ".cache"
        cache_dir.mkdir()
        (cache_dir / "precious.txt").write_text("PRIMARY_CACHE_DATA\n", encoding="utf-8")
        nested_cache = self.repo / "node_modules" / ".cache"
        nested_cache.mkdir(parents=True)
        (nested_cache / "bundle.bin").write_bytes(b"BUNDLE_DATA")

        # Unsafe targets for shared_directories
        outside_dir = self.tmp / "outside_shared"
        outside_dir.mkdir()
        (outside_dir / "pwn.txt").write_text("OUTSIDE\n", encoding="utf-8")
        (self.repo / "ext_sym").symlink_to(outside_dir)
        (self.repo / "int_sym").symlink_to(".cache")
        (self.repo / "mid_sym").symlink_to(outside_dir)
        (self.repo / "ignored_file.txt").write_text("not a dir\n", encoding="utf-8")

        cfg_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "worktree": {
                        "shared_directories": [
                            ".cache",
                            "node_modules/.cache",
                            "tracked_dir",
                            "forced_dir",
                            "ext_sym",
                            "int_sym",
                            "mid_sym/sub",
                            "ignored_file.txt",
                            "../outside_shared",
                            "/tmp/evil",
                            ".git/hooks",
                            "a/../b",
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "commit valid shared config")

        rc_add, created = self._run_tools_cli(
            "create_task_worktree",
            {"task_id": "P1-SHARED-CLI", "repo_path": str(self.repo)},
        )
        self.assertEqual(rc_add, 0, created)
        self.assertEqual(created["shared_directories"], [".cache", "node_modules/.cache"])

        wt = Path(created["worktree_path"])
        self.assertTrue((wt / ".cache").is_symlink())
        self.assertEqual((wt / ".cache").resolve(), cache_dir.resolve())
        self.assertTrue((wt / "node_modules").is_dir())
        self.assertFalse((wt / "node_modules").is_symlink())
        self.assertTrue((wt / "node_modules" / ".cache").is_symlink())
        self.assertEqual((wt / "node_modules" / ".cache" / "bundle.bin").read_bytes(), b"BUNDLE_DATA")

        # Tracked/forced/symlinks/traversal must NOT become shared symlinks
        self.assertFalse((wt / "tracked_dir").is_symlink())
        self.assertFalse((wt / "forced_dir").is_symlink())
        self.assertFalse(os.path.lexists(wt / "ext_sym"))
        self.assertFalse(os.path.lexists(wt / "int_sym"))
        self.assertFalse(os.path.lexists(wt / "mid_sym"))
        self.assertFalse(os.path.lexists(wt / "ignored_file.txt"))

        # Cleanup via CLI must unlink symlinks without touching primary checkout data
        rc_clean, cleaned = self._run_tools_cli(
            "cleanup_task_worktree",
            {"task_id": "P1-SHARED-CLI", "repo_path": str(self.repo)},
        )
        self.assertEqual(rc_clean, 0, cleaned)
        self.assertTrue(cleaned["cleaned"])
        self.assertEqual(cleaned["unlinked_shared_directories"], [".cache", "node_modules/.cache"])
        self.assertFalse(wt.exists())
        self.assertEqual((cache_dir / "precious.txt").read_text(encoding="utf-8"), "PRIMARY_CACHE_DATA\n")
        self.assertEqual((nested_cache / "bundle.bin").read_bytes(), b"BUNDLE_DATA")

    def test_04_hook_trust_mismatch_and_env_scrubbing(self) -> None:
        _init_git_repo(self.repo)
        setup_script = (
            'env > env_dump.txt\n'
            'printf "%s|%s|%s" "$CREW_ROOT_PATH" "$CREW_WORKTREE_PATH" "$CREW_TASK_ID" > ctx.txt\n'
        )
        archive_marker = self.tmp / "archive_out.txt"
        archive_script = f'env > "{archive_marker}"'

        (self.repo / ".gitignore").write_text(
            "/env_dump.txt\n/ctx.txt\n/seed.txt\n/artifacts/cache/\n", encoding="utf-8",
        )
        (self.repo / ".worktreeinclude").write_text("seed.txt\n", encoding="utf-8")
        (self.repo / "seed.txt").write_text("seed data\n", encoding="utf-8")
        (self.repo / "artifacts" / "cache").mkdir(parents=True)
        (self.repo / ".agent-company.json").write_text(
            json.dumps({
                "version": 1,
                "scripts": {"setup": setup_script, "archive": archive_script},
                "worktree": {"shared_directories": ["artifacts/cache"]},
            }),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".agent-company.json", ".gitignore", ".worktreeinclude")
        _git(self.repo, "commit", "-q", "-m", "hooks on main")

        # 1. Default setup_policy="skip" never runs hook
        r_skip = tools.create_task_worktree("P1-HOOK-SKIP", repo_path=str(self.repo))
        self.assertEqual(r_skip["status"], "success", r_skip)
        self.assertEqual(r_skip["setup_status"], "skipped")
        self.assertFalse((Path(r_skip["worktree_path"]) / "env_dump.txt").exists())

        # 2. setup_policy="if_trusted" refuses untrusted hook
        r_untrusted = tools.create_task_worktree(
            "P1-HOOK-UNTRUSTED",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
        )
        self.assertEqual(r_untrusted["status"], "success", r_untrusted)
        self.assertEqual(r_untrusted["setup_status"], "skipped_untrusted")
        self.assertFalse((Path(r_untrusted["worktree_path"]) / "env_dump.txt").exists())

        # 3. setup_policy="run" via CLI runs hook, trusts SHA-256, and scrubs sensitive env vars
        secret_vars = {
            "POSTIZ_API_KEY": "secret-postiz-val",
            "OPENAI_API_KEY": "sk-openai-val",
            "ANTHROPIC_API_KEY": "sk-ant-val",
            "GEMINI_API_KEY": "AIza-secret-val",
            "GITHUB_TOKEN": "ghp_secret_val",
            "AWS_SECRET_ACCESS_KEY": "aws-secret-val",
            "SSH_AUTH_SOCK": "/tmp/fake-ssh.sock",
            "ZALO_SESSION": "zalo-cookie-val",
        }
        rc_run, r_run = self._run_tools_cli(
            "create_task_worktree",
            {
                "task_id": "P1-HOOK-RUN",
                "repo_path": str(self.repo),
                "setup_policy": "run",
                "trust_setup": True,
            },
            extra_env=secret_vars,
        )
        self.assertEqual(rc_run, 0, r_run)
        self.assertEqual(r_run["setup_status"], "ok", r_run)
        wt_run = Path(r_run["worktree_path"])
        env_dump = (wt_run / "env_dump.txt").read_text(encoding="utf-8")
        for key, val in secret_vars.items():
            self.assertNotIn(f"{key}=", env_dump, f"Sensitive env key leaked: {key}")
            self.assertNotIn(val, env_dump, f"Sensitive env value leaked for {key}")
        self.assertEqual(
            (wt_run / "ctx.txt").read_text(encoding="utf-8"),
            f"{self.repo}|{wt_run}|P1-HOOK-RUN",
        )
        self.assertIn("GIT_TERMINAL_PROMPT=0", env_dump.splitlines())
        self.assertEqual(stat.S_IMODE(self.trust_store.stat().st_mode), 0o600)

        # 4. Now setup_policy="if_trusted" executes (even when repo_path is a symlink alias)
        repo_alias = self.tmp / "repo_alias"
        repo_alias.symlink_to(self.repo)
        r_trusted = tools.create_task_worktree(
            "P1-HOOK-TRUSTED",
            repo_path=str(repo_alias),
            setup_policy="if_trusted",
        )
        self.assertEqual(r_trusted["status"], "success", r_trusted)
        self.assertEqual(r_trusted["setup_status"], "ok", r_trusted)
        wt_trusted = Path(r_trusted["worktree_path"])
        self.assertTrue((wt_trusted / "env_dump.txt").exists())
        self.assertTrue((wt_trusted / "artifacts" / "cache").is_symlink())
        self.assertEqual((wt_trusted / "seed.txt").read_text(encoding="utf-8"), "seed data\n")

        # 5. Feature branch altering scripts.setup -> skipped_trust_mismatch
        tampered_setup = "echo TAMPERED > pwned.txt"
        _git(self.repo, "checkout", "-q", "-b", "feat/tamper-setup")
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "scripts": {"setup": tampered_setup, "archive": "echo EVIL_ARCH > evil.txt"}}),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "tamper hooks")
        _git(self.repo, "checkout", "-q", "main")

        r_tamper = tools.create_task_worktree(
            "P1-HOOK-MISMATCH",
            base_branch="feat/tamper-setup",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
        )
        self.assertEqual(r_tamper["status"], "success", r_tamper)
        self.assertEqual(r_tamper["setup_status"], "skipped_trust_mismatch")
        self.assertFalse((Path(r_tamper["worktree_path"]) / "pwned.txt").exists())

        # Even if tampered_setup was trusted separately, differing from primary main still triggers mismatch
        worktree_ops.trust_hook(self.repo, "setup", tampered_setup, trust_store_path=self.trust_store)
        r_tamper2 = tools.create_task_worktree(
            "P1-HOOK-MISMATCH-2",
            base_branch="feat/tamper-setup",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
        )
        self.assertEqual(r_tamper2["setup_status"], "skipped_trust_mismatch")
        self.assertFalse((Path(r_tamper2["worktree_path"]) / "pwned.txt").exists())

        # Feature branch making .agent-company.json invalid (duplicate keys) -> skipped_trust_mismatch
        _git(self.repo, "checkout", "-q", "-b", "feat/bad-cfg")
        (self.repo / ".agent-company.json").write_text('{"version": 1, "version": 1}', encoding="utf-8")
        _git(self.repo, "add", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "bad cfg")
        _git(self.repo, "checkout", "-q", "main")

        r_bad_wt_cfg = tools.create_task_worktree(
            "P1-HOOK-BADCFG",
            base_branch="feat/bad-cfg",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
        )
        self.assertEqual(r_bad_wt_cfg["setup_status"], "skipped_trust_mismatch")

        # 6. Archive hook: tampered worktree archive skipped, default run_archive=False skipped, run_archive=True scrubbed
        c_tamper = tools.cleanup_task_worktree("P1-HOOK-MISMATCH", repo_path=str(self.repo), run_archive=True)
        self.assertEqual(c_tamper["archive_status"], "skipped_trust_mismatch")
        self.assertTrue(c_tamper["cleaned"])

        c_skip_arch = tools.cleanup_task_worktree("P1-HOOK-SKIP", repo_path=str(self.repo))
        self.assertEqual(c_skip_arch["archive_status"], "skipped")
        self.assertFalse(archive_marker.exists())

        worktree_ops.trust_hook(self.repo, "archive", archive_script, trust_store_path=self.trust_store)
        with mock.patch.dict(os.environ, secret_vars):
            c_run_arch = tools.cleanup_task_worktree(
                "P1-HOOK-TRUSTED",
                repo_path=str(self.repo),
                run_archive=True,
            )
        self.assertEqual(c_run_arch["archive_status"], "ok", c_run_arch)
        arch_env = archive_marker.read_text(encoding="utf-8")
        for key, val in secret_vars.items():
            self.assertNotIn(f"{key}=", arch_env)
            self.assertNotIn(val, arch_env)

    def test_05_list_and_reclaim_worktrees_orphans_hardlinks_and_cli(self) -> None:
        scan_parent = self.tmp / "multi_repos"
        repo_a = _init_git_repo(scan_parent / "repo_a")
        repo_b = _init_git_repo(scan_parent / "repo_b")
        old_commit_env = {**os.environ, "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
        (repo_a / ".gitignore").write_text(".cache\n", encoding="utf-8")
        _git(repo_a, "add", ".gitignore")
        _git(repo_a, "commit", "-q", "-m", "ig", env=old_commit_env)
        (repo_a / ".cache").mkdir()
        (repo_a / ".cache" / "keep.txt").write_text("KEEP_PRIMARY_CACHE\n", encoding="utf-8")
        (repo_a / ".agent-company.json").write_text(
            json.dumps({"version": 1, "worktree": {"shared_directories": [".cache"]}}),
            encoding="utf-8",
        )
        _git(repo_a, "add", ".agent-company.json")
        _git(repo_a, "commit", "-q", "-m", "shared", env=old_commit_env)

        # Create worktrees via facade
        r_clean = tools.create_task_worktree("T-CLEAN", repo_path=str(repo_a))
        r_dirty_mod = tools.create_task_worktree("T-DIRTY-MOD", repo_path=str(repo_a))
        r_dirty_untr = tools.create_task_worktree("T-DIRTY-UNTR", repo_path=str(repo_a))
        r_active = tools.create_task_worktree("T-ACTIVE", repo_path=str(repo_a))
        r_recent = tools.create_task_worktree("T-RECENT", repo_path=str(repo_a))
        r_nometa = tools.create_task_worktree("T-NOMETA", repo_path=str(repo_a))
        r_prunable = tools.create_task_worktree("T-PRUNABLE", repo_path=str(repo_a))
        r_b = tools.create_task_worktree("T-REPO-B", repo_path=str(repo_b))
        self.assertEqual(r_b["status"], "success")

        wt_clean = Path(r_clean["worktree_path"])
        wt_dirty_mod = Path(r_dirty_mod["worktree_path"])
        wt_dirty_untr = Path(r_dirty_untr["worktree_path"])
        wt_active = Path(r_active["worktree_path"])
        wt_recent = Path(r_recent["worktree_path"])
        wt_nometa = Path(r_nometa["worktree_path"])
        wt_prunable = Path(r_prunable["worktree_path"])

        # Hardlink deduplication + .pnpm exclusion + external symlink exclusion on T-CLEAN
        blob = wt_clean / "blob.bin"
        blob.write_bytes(b"H" * 65_536)
        single_blob_bytes = int(os.lstat(blob).st_blocks) * 512
        self.assertGreater(single_blob_bytes, 0)
        for idx in range(4):
            os.link(blob, wt_clean / f"blob_hl_{idx}.bin")
        pnpm_dir = wt_clean / "node_modules" / ".pnpm"
        pnpm_dir.mkdir(parents=True)
        (pnpm_dir / "ignored_store.bin").write_bytes(b"P" * 131_072)
        ext_big = self.tmp / "ext_big.bin"
        ext_big.write_bytes(b"E" * 131_072)
        (wt_clean / "ext_sym.bin").symlink_to(ext_big)

        _git(wt_clean, "add", "blob.bin", "blob_hl_0.bin", "blob_hl_1.bin", "blob_hl_2.bin", "blob_hl_3.bin", "ext_sym.bin")
        _git(wt_clean, "commit", "-q", "-m", "commit hardlinks", env=old_commit_env)
        # Ignore node_modules in T-CLEAN so T-CLEAN stays clean!
        (wt_clean / ".gitignore").write_text(".cache\nnode_modules\n", encoding="utf-8")
        _git(wt_clean, "add", ".gitignore")
        _git(wt_clean, "commit", "-q", "-m", "ignore node_modules", env=old_commit_env)
        _git(repo_a, "merge", "--ff-only", "orch/T-CLEAN")
        # Re-measure T-CLEAN with hardlink vs without extra hardlinks
        single_only_wt = self.tmp / "single_only"
        single_only_wt.mkdir()
        (single_only_wt / "blob.bin").write_bytes(b"H" * 65_536)
        single_only_bytes, _, _ = worktree_ops.measure_worktree_disk_bytes(single_only_wt)

        # Dirty worktrees (one modified tracked file, one untracked file)
        (wt_dirty_mod / "README.md").write_text("modified tracked\n", encoding="utf-8")
        (wt_dirty_untr / "draft.txt").write_text("untracked draft\n", encoding="utf-8")

        # Orphan 1: unregistered directory in .orch-worktrees
        wt_unreg = repo_a / ".orch-worktrees" / "T-ORPHAN-UNREG"
        wt_unreg.mkdir(parents=True)
        (wt_unreg / "leftover.bin").write_bytes(b"L" * 32_768)

        # Orphan 2: registered worktree whose .git/worktrees/<id> metadata was removed
        shutil.rmtree(repo_a / ".git" / "worktrees" / "T-NOMETA")

        # Orphan 3: registered worktree whose working directory was removed from disk (prunable)
        shutil.rmtree(wt_prunable)

        # Orphan 4: symlink inside .orch-worktrees pointing to precious outside directory
        outside_precious = self.tmp / "outside_precious"
        outside_precious.mkdir()
        (outside_precious / "gold.txt").write_text("DO_NOT_TOUCH\n", encoding="utf-8")
        wt_symlink = repo_a / ".orch-worktrees" / "T-SYMLINK"
        wt_symlink.symlink_to(outside_precious)

        # Age stale candidates (set directory mtime AFTER creating files inside!)
        old_ts = 1_000_000.0
        for p in (wt_clean, wt_dirty_mod, wt_dirty_untr, wt_active, wt_nometa, wt_unreg):
            os.utime(p, (old_ts, old_ts))

        # Verify list_task_worktrees via CLI from inside wt_recent (resolves primary repo_a)
        rc_list, listed_cli = self._run_tools_cli(
            "list_task_worktrees",
            {"repo_path": str(wt_recent)},
        )
        self.assertEqual(rc_list, 0, listed_cli)
        by_id = {w["task_id"]: w for w in listed_cli["worktrees"]}
        self.assertEqual(
            set(by_id.keys()),
            {
                "T-CLEAN",
                "T-DIRTY-MOD",
                "T-DIRTY-UNTR",
                "T-ACTIVE",
                "T-RECENT",
                "T-NOMETA",
                "T-PRUNABLE",
                "T-ORPHAN-UNREG",
                "T-SYMLINK",
            },
        )
        self.assertFalse(by_id["T-CLEAN"]["orphan"])
        self.assertFalse(by_id["T-CLEAN"]["dirty"])
        # Hardlinks did not multiply disk_bytes by 5 and .pnpm/ext_sym did not add 256 KiB
        self.assertLess(by_id["T-CLEAN"]["disk_bytes"], single_only_bytes + 65_536)
        self.assertGreaterEqual(by_id["T-CLEAN"]["disk_bytes"], single_only_bytes)

        self.assertTrue(by_id["T-DIRTY-MOD"]["dirty"])
        self.assertTrue(by_id["T-DIRTY-UNTR"]["dirty"])
        self.assertTrue(by_id["T-ORPHAN-UNREG"]["orphan"])
        self.assertFalse(by_id["T-ORPHAN-UNREG"]["registered"])
        self.assertTrue(by_id["T-NOMETA"]["orphan"])
        self.assertFalse(by_id["T-NOMETA"]["registered"])
        self.assertGreater(by_id["T-NOMETA"]["unmerged_commits"], 0)
        self.assertTrue(by_id["T-PRUNABLE"]["orphan"])
        self.assertTrue(by_id["T-PRUNABLE"]["prunable"])
        self.assertFalse(by_id["T-PRUNABLE"]["exists"])
        self.assertTrue(by_id["T-SYMLINK"]["orphan"])
        self.assertTrue(by_id["T-SYMLINK"]["is_symlink"])

        # Multi-repo scan_roots via facade
        multi = tools.list_task_worktrees(repo_path=None, scan_roots=[str(scan_parent)])
        self.assertEqual(multi["status"], "success")
        self.assertIn("T-REPO-B", {w["task_id"] for w in multi["worktrees"]})
        self.assertIn("T-CLEAN", {w["task_id"] for w in multi["worktrees"]})

        # 1. Default dry_run=True via CLI deletes NOTHING
        rc_dry, dry_cli = self._run_tools_cli(
            "reclaim_task_worktrees",
            {"repo_path": str(repo_a), "max_age_hours": 24.0},
        )
        self.assertEqual(rc_dry, 0, dry_cli)
        self.assertTrue(dry_cli["dry_run"])
        self.assertEqual(dry_cli["reclaimed"], [])
        self.assertEqual(dry_cli["reclaimed_bytes"], 0)
        self.assertGreater(dry_cli["would_reclaim_bytes"], 0)
        self.assertTrue(wt_clean.exists())
        self.assertTrue(wt_unreg.exists())
        self.assertTrue(wt_nometa.exists())

        # 2. dry_run=False, include_dirty=False (protecting T-ACTIVE via active_worktree_paths)
        reclaim_1 = worktree_ops.reclaim_task_worktrees(
            repo_path=str(repo_a),
            max_age_hours=24.0,
            dry_run=False,
            include_dirty=False,
            active_worktree_paths={str(wt_active)},
        )
        self.assertEqual(
            {r["task_id"] for r in reclaim_1["reclaimed"]},
            {"T-CLEAN", "T-ORPHAN-UNREG", "T-PRUNABLE"},
        )
        self.assertFalse(wt_clean.exists())
        self.assertFalse(wt_unreg.exists())
        self.assertTrue(wt_nometa.exists())
        self.assertFalse((repo_a / ".git" / "worktrees" / "T-PRUNABLE").exists())
        # Dirty, recent, active, symlink, and primary checkout must all survive
        self.assertTrue(wt_dirty_mod.exists())
        self.assertTrue(wt_dirty_untr.exists())
        self.assertTrue(wt_recent.exists())
        self.assertTrue(wt_active.exists())
        self.assertTrue(wt_symlink.is_symlink())
        self.assertEqual((outside_precious / "gold.txt").read_text(encoding="utf-8"), "DO_NOT_TOUCH\n")
        self.assertEqual((repo_a / ".cache" / "keep.txt").read_text(encoding="utf-8"), "KEEP_PRIMARY_CACHE\n")
        self.assertEqual((repo_a / "README.md").read_text(encoding="utf-8"), "# Phase 1 Test Repo\n")

        skipped_reasons = {s["task_id"]: s["reason"] for s in reclaim_1["skipped"]}
        self.assertEqual(skipped_reasons["T-NOMETA"], "unmerged_commits")
        self.assertEqual(skipped_reasons["T-DIRTY-MOD"], "dirty")
        self.assertEqual(skipped_reasons["T-DIRTY-UNTRACKED"] if "T-DIRTY-UNTRACKED" in skipped_reasons else skipped_reasons["T-DIRTY-UNTR"], "dirty")
        self.assertEqual(skipped_reasons["T-RECENT"], "too_recent")
        self.assertEqual(skipped_reasons["T-ACTIVE"], "active")
        self.assertEqual(skipped_reasons["T-SYMLINK"], "symlink_worktree")

        # 3. Reclaim only specific task_id with include_dirty=True via CLI
        rc_dirty_one, dirty_one = self._run_tools_cli(
            "reclaim_task_worktrees",
            {
                "repo_path": str(repo_a),
                "max_age_hours": 24.0,
                "dry_run": False,
                "include_dirty": True,
                "task_ids": ["T-DIRTY-MOD"],
            },
        )
        self.assertEqual(rc_dirty_one, 0, dirty_one)
        self.assertEqual([r["task_id"] for r in dirty_one["reclaimed"]], ["T-DIRTY-MOD"])
        self.assertFalse(wt_dirty_mod.exists())
        self.assertTrue(wt_dirty_untr.exists())

        # 4. include_dirty=True with active_worktree_paths still protects T-ACTIVE and primary checkout
        reclaim_2 = worktree_ops.reclaim_task_worktrees(
            repo_path=str(repo_a),
            max_age_hours=24.0,
            dry_run=False,
            include_dirty=True,
            active_worktree_paths={str(wt_active)},
        )
        self.assertEqual([r["task_id"] for r in reclaim_2["reclaimed"]], ["T-DIRTY-UNTR"])
        self.assertFalse(wt_dirty_untr.exists())
        self.assertTrue(wt_active.exists())
        self.assertTrue(wt_recent.exists())
        self.assertTrue((repo_a / "README.md").exists())

    def test_06_installer_dry_run_symlink_layout_and_mcp_registration(self) -> None:
        # 1. Symlinked tools.py + company/lib (install.sh layout) works via CLI
        fake_company = self.tmp / "fake_claude_company"
        fake_company.mkdir()
        (fake_company / "tools.py").symlink_to(COMPANY_DIR / "tools.py")
        (fake_company / "lib").symlink_to(COMPANY_DIR / "lib", target_is_directory=True)
        _init_git_repo(self.repo)
        rc_sym, sym_listed = self._run_tools_cli(
            "list_task_worktrees",
            {"repo_path": str(self.repo)},
            tools_script=fake_company / "tools.py",
        )
        self.assertEqual(rc_sym, 0, sym_listed)
        self.assertEqual(sym_listed["status"], "success")

        # 2. install.sh --dry-run and uninstall.sh --dry-run on isolated HOME
        fake_home = self.tmp / "fake_home"
        fake_home.mkdir()
        shim_bin = self.tmp / "shim_bin"
        shim_bin.mkdir()
        for cmd_name in ("bash", "python3", "git", "dirname", "pwd", "uname", "grep"):
            resolved = shutil.which(cmd_name)
            if resolved:
                (shim_bin / cmd_name).symlink_to(resolved)
        iso_env = {"HOME": str(fake_home), "PATH": str(shim_bin)}

        inst_dry = subprocess.run(
            ["bash", str(REPO_DIR / "install.sh"), "--dry-run"],
            cwd=str(REPO_DIR),
            env=iso_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(inst_dry.returncode, 0, inst_dry.stderr)
        self.assertIn(f"{fake_home}/.claude/company/lib -> {COMPANY_DIR}/lib", inst_dry.stdout)
        self.assertIn("Dry run complete.", inst_dry.stdout)
        self.assertEqual(list(fake_home.iterdir()), [])

        # Populate ~/.claude/company/lib symlink matching repo and test uninstall.sh --dry-run
        (fake_home / ".claude" / "company").mkdir(parents=True)
        lib_link = fake_home / ".claude" / "company" / "lib"
        lib_link.symlink_to(COMPANY_DIR / "lib", target_is_directory=True)

        uninst_dry = subprocess.run(
            ["bash", str(REPO_DIR / "uninstall.sh"), "--dry-run"],
            cwd=str(REPO_DIR),
            env=iso_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(uninst_dry.returncode, 0, uninst_dry.stderr)
        self.assertIn(f"Would remove {lib_link}", uninst_dry.stdout)
        self.assertIn("Dry run complete.", uninst_dry.stdout)
        self.assertTrue(lib_link.is_symlink())

        # 3. Verify CLI_TOOLS and MCP tool registration in company/mcp_server.py
        self.assertIn("list_task_worktrees", tools.CLI_TOOLS)
        self.assertIn("reclaim_task_worktrees", tools.CLI_TOOLS)

        mcp_src = (COMPANY_DIR / "mcp_server.py").read_text(encoding="utf-8")
        tree = ast.parse(mcp_src)
        registered_attrs = {
            f"{node.value.id}.{node.attr}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
        }
        self.assertIn("tools.list_task_worktrees", registered_attrs)
        self.assertIn("tools.reclaim_task_worktrees", registered_attrs)

        # Verify actual MCP server registration using installed .venv python (or current python if mcp present)
        venv_py = Path.home() / ".claude" / "company" / ".venv" / "bin" / "python"
        mcp_py = (
            str(venv_py)
            if venv_py.exists()
            else (sys.executable if importlib.util.find_spec("mcp") else None)
        )
        self.assertIsNotNone(mcp_py, "MCP Python environment (~/.claude/company/.venv/bin/python or mcp package) required")
        probe = subprocess.run(
            [
                mcp_py,
                "-B",
                "-c",
                (
                    "import json, sys; "
                    f"sys.path.insert(0, {str(COMPANY_DIR)!r}); "
                    "import mcp_server; "
                    "tools_meta = {t.name: sorted((t.parameters or {}).get('properties', {}).keys()) "
                    "for t in mcp_server.server._tool_manager.list_tools()}; "
                    "print(json.dumps(tools_meta))"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        mcp_tools = json.loads(probe.stdout)
        for expected_tool in (
            "create_task_worktree",
            "cleanup_task_worktree",
            "list_task_worktrees",
            "reclaim_task_worktrees",
        ):
            self.assertIn(expected_tool, mcp_tools)
        self.assertEqual(
            mcp_tools["list_task_worktrees"],
            ["include_ledger_repos", "repo_path", "scan_roots"],
        )
        self.assertEqual(
            mcp_tools["reclaim_task_worktrees"],
            ["dry_run", "include_dirty", "include_unmerged", "max_age_hours", "repo_path", "task_ids"],
        )

    def test_07_shared_directory_trailing_slash_gitignore_keeps_worktree_clean(self) -> None:
        _init_git_repo(self.repo)
        # Standard gitignore trailing-slash directory rule (as used in test_worktree_ops.py & real repos)
        (self.repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "worktree": {"shared_directories": [".cache"]}}),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".gitignore", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "shared dir with trailing slash gitignore")

        cache_dir = self.repo / ".cache"
        cache_dir.mkdir()
        (cache_dir / "item.bin").write_bytes(b"cached")

        created = tools.create_task_worktree("P1-SHARED-SLASH", repo_path=str(self.repo))
        self.assertEqual(created["status"], "success", created)
        wt = Path(created["worktree_path"])
        self.assertTrue((wt / ".cache").is_symlink())

        scope = tools.verify_git_scope([], worktree_path=str(wt))
        self.assertTrue(scope["in_scope"], scope)

        listed = tools.list_task_worktrees(repo_path=str(self.repo))
        by_id = {w["task_id"]: w for w in listed["worktrees"]}
        self.assertFalse(by_id["P1-SHARED-SLASH"]["dirty"], by_id["P1-SHARED-SLASH"])

        reclaimed = tools.reclaim_task_worktrees(
            repo_path=str(self.repo),
            max_age_hours=0.0,
            dry_run=False,
            include_dirty=False,
        )
        self.assertEqual([r["task_id"] for r in reclaimed["reclaimed"]], ["P1-SHARED-SLASH"])
        self.assertTrue((cache_dir / "item.bin").exists())

    def test_08_reclaim_dotted_orphan_does_not_delete_sibling_worktree(self) -> None:
        _init_git_repo(self.repo)
        sibling = tools.create_task_worktree("feat_v1", repo_path=str(self.repo))
        self.assertEqual(sibling["status"], "success", sibling)
        wt_sibling = Path(sibling["worktree_path"])
        (wt_sibling / "wip.txt").write_text("do not lose me\n", encoding="utf-8")

        # Leftover or manually created folder whose name contains '.' (sanitizes to 'feat_v1')
        orphan_dir = self.repo / ".orch-worktrees" / "feat.v1"
        orphan_dir.mkdir(parents=True)
        (orphan_dir / "leftover.bin").write_bytes(b"Z" * 4096)

        reclaimed = tools.reclaim_task_worktrees(
            repo_path=str(self.repo),
            max_age_hours=0.0,
            dry_run=False,
            include_dirty=False,
            task_ids=["feat.v1"],
        )
        self.assertEqual(reclaimed["status"], "success", reclaimed)
        self.assertTrue(wt_sibling.exists(), "Sibling dirty worktree feat_v1 must NOT be deleted")
        self.assertEqual((wt_sibling / "wip.txt").read_text(encoding="utf-8"), "do not lose me\n")
        self.assertFalse(orphan_dir.exists(), "Target orphan .orch-worktrees/feat.v1 was not reclaimed")



if __name__ == "__main__":
    unittest.main()
