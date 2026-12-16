"""Unit and integration tests for company/lib/worktree_ops.py.

Run with either:
  python3 -B -m unittest company/test_worktree_ops.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_worktree_ops.py
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

from lib import worktree_ops  # noqa: E402


def _init_git_repo(repo: Path, *, commit_env: dict[str, str] | None = None) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=commit_env, check=True)


class WorktreeOpsTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.repo = self.tmp / "repo"
        self.trust_store = self.tmp / "state" / "trusted_hooks.json"
        env_guard = mock.patch.dict(os.environ, {
            "CREW_RUNS_DIR": str(self.tmp / "state"),
            "CREW_LEDGER_DB": str(self.tmp / "state" / "ledger.sqlite"),
            "CREW_TRUSTED_HOOKS_PATH": str(self.trust_store),
        })
        env_guard.start()
        self.addCleanup(env_guard.stop)
        worktree_ops.clear_apfs_cache()

    def tearDown(self) -> None:
        worktree_ops.clear_apfs_cache()
        self.tmp_obj.cleanup()

    def test_is_safe_relative_path(self) -> None:
        valid = [
            ".env",
            "a/b/c.txt",
            "node_modules/.cache",
            ".github/workflows/ci.yml",
            "dir.git/file",
        ]
        for path in valid:
            self.assertTrue(worktree_ops.is_safe_relative_path(path), f"Expected safe: {path!r}")

        invalid = [
            "",
            ".",
            "..",
            "../secret",
            "a/../b",
            "./.env",
            "/etc/passwd",
            "\\etc\\passwd",
            "C:\\Windows\\System32",
            "D:secret.txt",
            ".git",
            ".git/config",
            "sub/.git/hooks",
            "sub/.GIT/HEAD",
            "a//b",
            "bad\x00path",
        ]
        for path in invalid:
            self.assertFalse(worktree_ops.is_safe_relative_path(path), f"Expected unsafe: {path!r}")

    def test_parse_worktreeinclude_rules_and_limits(self) -> None:
        self.repo.mkdir()
        (self.repo / ".worktreeinclude").write_text(
            "\n"
            "# Comment line\n"
            "  .env  \n"
            "./.env\n"
            "sub\\nested/\n"
            "sub/nested\n"
            "*.log\n"
            "secret?.txt\n"
            "!.env.example\n"
            "../escape.txt\n"
            "/etc/passwd\n"
            "C:\\Windows\\win.ini\n"
            ".git/config\n",
            encoding="utf-8",
        )
        paths, warnings = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(paths, [".env", "sub/nested"])
        self.assertGreaterEqual(len(warnings), 6)

        # Path count limit (1,000)
        many_lines = "\n".join(f"file_{i}.txt" for i in range(1050)) + "\n"
        (self.repo / ".worktreeinclude").write_text(many_lines, encoding="utf-8")
        paths_cap, warnings_cap = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(len(paths_cap), worktree_ops.MAX_WORKTREEINCLUDE_PATHS)
        self.assertTrue(any("1000" in w for w in warnings_cap))

        # Size limit (> 256 KiB)
        (self.repo / ".worktreeinclude").write_bytes(b"a\n" * (worktree_ops.MAX_WORKTREEINCLUDE_BYTES // 2 + 10))
        paths_big, warnings_big = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(paths_big, [])
        self.assertTrue(any("exceeds maximum size" in w for w in warnings_big))

        # Symlink rejection
        outside = self.tmp / "outside_include"
        outside.write_text(".env\n", encoding="utf-8")
        (self.repo / ".worktreeinclude").unlink()
        (self.repo / ".worktreeinclude").symlink_to(outside)
        paths_sym, warnings_sym = worktree_ops.parse_worktreeinclude(self.repo)
        self.assertEqual(paths_sym, [])
        self.assertTrue(any("symlink" in w.lower() for w in warnings_sym))

    def test_worktreeinclude_copy_gitignored_and_block_escapes(self) -> None:
        _init_git_repo(self.repo)
        outside_file = self.tmp / "outside_secret.txt"
        outside_file.write_text("TOP_SECRET=1\n", encoding="utf-8")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "leak.txt").write_text("LEAK=1\n", encoding="utf-8")

        (self.repo / ".gitignore").write_text(
            ".env\n"
            ".env.local\n"
            "internal_link\n"
            "escape_link\n"
            "git_link\n"
            "mid_escape/\n"
            "ignored_dir/\n",
            encoding="utf-8",
        )
        (self.repo / "tracked.txt").write_text("original\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore", "tracked.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add gitignore"], cwd=self.repo, check=True)

        # Create ignored files & dirs in primary checkout
        (self.repo / ".env").write_text("APP_MODE=dev\n", encoding="utf-8")
        (self.repo / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
        (self.repo / "internal_link").symlink_to(".env.local")
        (self.repo / "escape_link").symlink_to(outside_file)
        (self.repo / "git_link").symlink_to(".git/config")
        (self.repo / "mid_escape").symlink_to(outside_dir)

        ign_dir = self.repo / "ignored_dir"
        ign_dir.mkdir()
        (ign_dir / "data.txt").write_text("cached\n", encoding="utf-8")
        (ign_dir / "nested_link").symlink_to("data.txt")

        # Modify tracked.txt locally so we can prove it is NOT copied over worktree
        (self.repo / "tracked.txt").write_text("dirty primary change\n", encoding="utf-8")

        (self.repo / ".worktreeinclude").write_text(
            ".env\n"
            "internal_link\n"
            "ignored_dir\n"
            "tracked.txt\n"
            "escape_link\n"
            "git_link\n"
            "mid_escape/leak.txt\n"
            "nonexistent.txt\n",
            encoding="utf-8",
        )

        res = worktree_ops.create_worktree(
            "T-INC-1",
            base_branch="main",
            repo_path=str(self.repo),
            trust_store_path=self.trust_store,
        )
        self.assertEqual(res["status"], "success", res)
        wt = Path(res["worktree_path"])

        self.assertEqual((wt / ".env").read_text(encoding="utf-8"), "APP_MODE=dev\n")
        self.assertEqual((wt / "internal_link").read_text(encoding="utf-8"), "LOCAL=1\n")
        self.assertEqual((wt / "ignored_dir" / "data.txt").read_text(encoding="utf-8"), "cached\n")
        self.assertTrue((wt / "ignored_dir" / "nested_link").is_symlink())

        # Tracked file must remain original from git HEAD
        self.assertEqual((wt / "tracked.txt").read_text(encoding="utf-8"), "original\n")

        # Symlink escapes must NEVER exist in worktree
        self.assertFalse(os.path.lexists(wt / "escape_link"))
        self.assertFalse(os.path.lexists(wt / "git_link"))
        self.assertFalse(os.path.lexists(wt / "mid_escape"))
        self.assertTrue(any("escape_link" in w for w in res["warnings"]))
        self.assertTrue(any("git_link" in w for w in res["warnings"]))
        self.assertTrue(any("mid_escape" in w for w in res["warnings"]))

    def test_apfs_clone_vs_fallback_and_copy_budget(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text("big.bin\nfolder/\nsmall.txt\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "gitignore"], cwd=self.repo, check=True)

        (self.repo / "big.bin").write_bytes(b"X" * 4096)
        (self.repo / "small.txt").write_bytes(b"ok")
        (self.repo / "folder").mkdir()
        (self.repo / "folder" / "item.bin").write_bytes(b"Y" * 2048)
        (self.repo / ".worktreeinclude").write_text("big.bin\nfolder\nsmall.txt\n", encoding="utf-8")

        # 1. On macOS APFS: clone does NOT charge byte budget
        if sys.platform == "darwin" and worktree_ops.is_apfs_volume(self.repo):
            wt_apfs = self.tmp / "wt_apfs"
            wt_apfs.mkdir()
            tiny_byte_budget = worktree_ops.WorktreeCopyBudget(max_bytes=1, max_entries=100)
            apfs_res = worktree_ops.apply_worktreeinclude(
                self.repo, wt_apfs, budget=tiny_byte_budget
            )
            methods = {item["path"]: item["method"] for item in apfs_res["copied"]}
            self.assertEqual(methods.get("big.bin"), "apfs_clone")
            self.assertEqual(methods.get("folder"), "apfs_clone")
            self.assertEqual(tiny_byte_budget.used_bytes, 0)
            self.assertGreaterEqual(tiny_byte_budget.used_entries, 4)

            # Entry budget still enforced for APFS
            wt_entry_cap = self.tmp / "wt_entry_cap"
            wt_entry_cap.mkdir()
            tight_entries = worktree_ops.WorktreeCopyBudget(max_bytes=10**9, max_entries=1)
            cap_res = worktree_ops.apply_worktreeinclude(self.repo, wt_entry_cap, budget=tight_entries)
            self.assertEqual(len(cap_res["copied"]), 1)
            self.assertTrue(any("entry budget" in w for w in cap_res["warnings"]))

        # 2. Fallback (non-APFS / cross-device): charges byte budget and skips over-budget items
        wt_fallback = self.tmp / "wt_fallback"
        wt_fallback.mkdir()
        fallback_budget = worktree_ops.WorktreeCopyBudget(max_bytes=3000, max_entries=100)
        with mock.patch.object(worktree_ops, "_can_apfs_clone", return_value=False):
            fb_res = worktree_ops.apply_worktreeinclude(self.repo, wt_fallback, budget=fallback_budget)

        copied_map = {item["path"]: item for item in fb_res["copied"]}
        self.assertNotIn("big.bin", copied_map)  # 4096 > 3000 -> skipped
        self.assertIn("folder", copied_map)      # 2048 <= 3000 -> copied
        self.assertIn("small.txt", copied_map)   # 2048 + 2 <= 3000 -> copied
        self.assertEqual(copied_map["folder"]["method"], "copy")
        self.assertEqual(fallback_budget.used_bytes, 2050)
        self.assertTrue(any("byte budget" in w for w in fb_res["warnings"]))

        # 3. Existing destination preserved (never overwritten)
        wt_existing = self.tmp / "wt_existing"
        wt_existing.mkdir()
        (wt_existing / "small.txt").write_text("KEEP_ME", encoding="utf-8")
        with mock.patch.object(worktree_ops, "_can_apfs_clone", return_value=False):
            worktree_ops.apply_worktreeinclude(self.repo, wt_existing)
        self.assertEqual((wt_existing / "small.txt").read_text(encoding="utf-8"), "KEEP_ME")

    def test_load_repo_config_validation_and_duplicate_keys(self) -> None:
        self.repo.mkdir()
        default_cfg = worktree_ops.load_repo_config(self.repo)
        self.assertFalse(default_cfg["exists"])
        self.assertEqual(default_cfg["version"], 1)
        self.assertTrue(default_cfg["gate"]["secret_scan"])

        # Valid complete config
        cfg_file = self.repo / ".agent-company.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "worktree": {
                        "shared_directories": [".cache", "./node_modules/.cache/"],
                        "include_copy_budget_mb": 512,
                        "include_max_entries": 10000,
                    },
                    "scripts": {"setup": "echo setup", "archive": "echo archive"},
                    "gate": {
                        "secret_scan": True,
                        "lint_command": "ruff check .",
                        "typecheck_command": None,
                        "max_new_file_lines": 400,
                        "ratchet_baseline_file": ".ratchet.json",
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded = worktree_ops.load_repo_config(self.repo)
        self.assertTrue(loaded["exists"])
        self.assertEqual(loaded["worktree"]["shared_directories"], [".cache", "node_modules/.cache"])
        self.assertEqual(loaded["worktree"]["include_copy_budget_mb"], 512)
        self.assertEqual(loaded["scripts"]["setup"], "echo setup")
        self.assertEqual(loaded["gate"]["max_new_file_lines"], 400)

        # Duplicate keys rejected (top-level and nested)
        cfg_file.write_text('{"version": 1, "version": 1}', encoding="utf-8")
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)

        cfg_file.write_text(
            '{"version": 1, "scripts": {"setup": "echo 1", "setup": "echo 2"}}',
            encoding="utf-8",
        )
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)

        # Boolean version rejected (True == 1 in Python!)
        cfg_file.write_text('{"version": true}', encoding="utf-8")
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)

        # Symlink rejected
        real_cfg = self.tmp / "real_cfg.json"
        real_cfg.write_text('{"version": 1}', encoding="utf-8")
        cfg_file.unlink()
        cfg_file.symlink_to(real_cfg)
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)
        cfg_file.unlink()

        # Oversized config (> 256 KiB) rejected
        cfg_file.write_text('{"version": 1, "pad": "' + ("a" * 270_000) + '"}', encoding="utf-8")
        with self.assertRaises(worktree_ops.RepoConfigError):
            worktree_ops.load_repo_config(self.repo)

    def test_shared_directories_order_and_safe_cleanup(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text(".cache/\next_sym/\n", encoding="utf-8")
        (self.repo / "tracked_dir").mkdir()
        (self.repo / "tracked_dir" / "a.txt").write_text("tracked\n", encoding="utf-8")
        (self.repo / ".agent-company.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "worktree": {
                        "shared_directories": [".cache", "tracked_dir", "ext_sym", "../bad"],
                    },
                }
            ),
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", ".gitignore", "tracked_dir/a.txt", ".agent-company.json"],
            cwd=self.repo,
            check=True,
        )
        subprocess.run(["git", "commit", "-q", "-m", "config"], cwd=self.repo, check=True)

        # Create real ignored .cache and a symlink ext_sym pointing outside
        cache_dir = self.repo / ".cache"
        cache_dir.mkdir()
        (cache_dir / "precious.txt").write_text("DO_NOT_DELETE\n", encoding="utf-8")
        ext_target = self.tmp / "ext_target"
        ext_target.mkdir()
        (self.repo / "ext_sym").symlink_to(ext_target)

        # Also list .cache in .worktreeinclude to verify shared_directories runs FIRST and is preserved
        (self.repo / ".worktreeinclude").write_text(".cache\n", encoding="utf-8")

        created = worktree_ops.create_worktree(
            "T-SHARED-1",
            base_branch="main",
            repo_path=str(self.repo),
            trust_store_path=self.trust_store,
        )
        self.assertEqual(created["status"], "success", created)
        self.assertEqual(created["shared_directories"], [".cache"])
        wt = Path(created["worktree_path"])
        self.assertTrue((wt / ".cache").is_symlink())
        self.assertEqual((wt / ".cache" / "precious.txt").read_text(encoding="utf-8"), "DO_NOT_DELETE\n")
        self.assertFalse((wt / "tracked_dir").is_symlink())
        self.assertFalse(os.path.lexists(wt / "ext_sym"))

        # Cleanup must unlink symlink only and preserve primary checkout .cache contents
        cleaned = worktree_ops.cleanup_worktree(
            "T-SHARED-1",
            repo_path=str(self.repo),
            trust_store_path=self.trust_store,
        )
        self.assertEqual(cleaned["status"], "success", cleaned)
        self.assertTrue(cleaned["cleaned"])
        self.assertEqual(cleaned["unlinked_shared_directories"], [".cache"])
        self.assertTrue((cache_dir / "precious.txt").exists())
        self.assertEqual((cache_dir / "precious.txt").read_text(encoding="utf-8"), "DO_NOT_DELETE\n")

    def test_hook_trust_store_permissions_env_scrubbing_and_tamper_detection(self) -> None:
        _init_git_repo(self.repo)
        setup_script = (
            'printf "%s|%s|%s|%s|%s|%s" '
            '"$CREW_ROOT_PATH" "$CREW_WORKTREE_PATH" "$CREW_TASK_ID" '
            '"${POSTIZ_API_KEY:-NONE}" "${ANTHROPIC_API_KEY:-NONE}" "${DB_PASSWORD:-NONE}" '
            '> setup_ran.txt'
        )
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "scripts": {"setup": setup_script}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add setup hook"], cwd=self.repo, check=True)

        # 1. Default setup_policy="skip" does not run hook
        r_skip = worktree_ops.create_worktree(
            "T-HOOK-SKIP",
            base_branch="main",
            repo_path=str(self.repo),
            trust_store_path=self.trust_store,
        )
        self.assertEqual(r_skip["status"], "success", r_skip)
        self.assertEqual(r_skip["setup_status"], "skipped")
        self.assertTrue(r_skip["setup_sha256"])
        self.assertFalse((Path(r_skip["worktree_path"]) / "setup_ran.txt").exists())

        # 2. setup_policy="if_trusted" before trusting -> skipped_untrusted
        r_untrusted = worktree_ops.create_worktree(
            "T-HOOK-UNTRUST",
            base_branch="main",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
            trust_store_path=self.trust_store,
        )
        self.assertEqual(r_untrusted["setup_status"], "skipped_untrusted")
        self.assertFalse((Path(r_untrusted["worktree_path"]) / "setup_ran.txt").exists())

        # 3. setup_policy="run" with trust_setup=True runs in scrubbed env & persists 0o600 trust store
        secret_env = {
            "POSTIZ_API_KEY": "postiz_secret_123",
            "ANTHROPIC_API_KEY": "sk-ant-secret",
            "OPENAI_API_KEY": "sk-openai-secret",
            "MY_CUSTOM_TOKEN": "tok-secret",
            "DB_PASSWORD": "super-secret-password",
        }
        with mock.patch.dict(os.environ, secret_env):
            r_run = worktree_ops.create_worktree(
                "T-HOOK-RUN",
                base_branch="main",
                repo_path=str(self.repo),
                setup_policy="run",
                trust_setup=True,
                trust_store_path=self.trust_store,
            )
        self.assertEqual(r_run["status"], "success", r_run)
        self.assertEqual(r_run["setup_status"], "ok", r_run)
        wt_run = Path(r_run["worktree_path"])
        out_text = (wt_run / "setup_ran.txt").read_text(encoding="utf-8")
        parts = out_text.split("|")
        self.assertEqual(parts[0], str(self.repo))
        self.assertEqual(parts[1], str(wt_run))
        self.assertEqual(parts[2], "T-HOOK-RUN")
        self.assertEqual(parts[3:], ["NONE", "NONE", "NONE"])

        # Verify trust store permissions (0o700 dir, 0o600 file)
        self.assertTrue(self.trust_store.exists())
        self.assertEqual(stat.S_IMODE(os.stat(self.trust_store.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.trust_store).st_mode), 0o600)

        # 4. Now setup_policy="if_trusted" executes automatically
        r_trusted = worktree_ops.create_worktree(
            "T-HOOK-TRUSTED",
            base_branch="main",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
            trust_store_path=self.trust_store,
        )
        self.assertEqual(r_trusted["setup_status"], "ok", r_trusted)
        self.assertTrue((Path(r_trusted["worktree_path"]) / "setup_ran.txt").exists())

        # 5. Feature branch tampering with scripts.setup -> skipped_trust_mismatch
        subprocess.run(["git", "checkout", "-q", "-b", "tamper-branch"], cwd=self.repo, check=True)
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "scripts": {"setup": "echo PWNED > pwned.txt"}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "tamper setup"], cwd=self.repo, check=True)
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.repo, check=True)

        r_tamper = worktree_ops.create_worktree(
            "T-HOOK-TAMPER",
            base_branch="tamper-branch",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
            trust_store_path=self.trust_store,
        )
        self.assertEqual(r_tamper["status"], "success", r_tamper)
        self.assertEqual(r_tamper["setup_status"], "skipped_trust_mismatch")
        self.assertFalse((Path(r_tamper["worktree_path"]) / "pwned.txt").exists())

    def test_archive_hook_default_skip_and_opt_in(self) -> None:
        _init_git_repo(self.repo)
        marker = self.tmp / "archive_marker.txt"
        archive_script = f'printf "%s:%s" "$CREW_TASK_ID" "${{POSTIZ_API_KEY:-NONE}}" > "{marker}"'
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "scripts": {"archive": archive_script}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "archive hook"], cwd=self.repo, check=True)

        # Default run_archive=False does not execute archive script
        worktree_ops.create_worktree("T-ARCH-1", repo_path=str(self.repo), trust_store_path=self.trust_store)
        c1 = worktree_ops.cleanup_worktree("T-ARCH-1", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(c1["archive_status"], "skipped")
        self.assertFalse(marker.exists())

        # An approved archive hook executes with scrubbed env.
        worktree_ops.create_worktree("T-ARCH-2", repo_path=str(self.repo), trust_store_path=self.trust_store)
        with mock.patch.dict(os.environ, {"POSTIZ_API_KEY": "leaked_key"}):
            c2 = worktree_ops.cleanup_worktree(
                "T-ARCH-2",
                repo_path=str(self.repo),
                run_archive=True,
                trust_archive=True,
                trust_store_path=self.trust_store,
            )
        self.assertEqual(c2["archive_status"], "ok", c2)
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8"), "T-ARCH-2:NONE")

    def test_measure_disk_bytes_dedup_hardlinks_and_exclude_pnpm_and_symlinks(self) -> None:
        wt = self.tmp / "measure_wt"
        wt.mkdir()
        data_file = wt / "blob.bin"
        data_file.write_bytes(b"Z" * 65536)
        single_bytes = int(os.lstat(data_file).st_blocks) * 512
        self.assertGreater(single_bytes, 0)

        # Hardlink must not double-count
        os.link(data_file, wt / "blob_hardlink.bin")

        # Symlink to large outside file must be ignored
        outside_big = self.tmp / "outside_huge.bin"
        outside_big.write_bytes(b"W" * 131072)
        (wt / "sym_big").symlink_to(outside_big)

        # .pnpm virtual store must be excluded
        pnpm_dir = wt / "node_modules" / ".pnpm"
        pnpm_dir.mkdir(parents=True)
        (pnpm_dir / "store.bin").write_bytes(b"P" * 131072)

        measured, walked, truncated = worktree_ops.measure_worktree_disk_bytes(wt)
        self.assertFalse(truncated)
        self.assertGreater(walked, 0)
        self.assertEqual(measured, single_bytes)

    def test_list_and_reclaim_worktrees_orphan_dirty_active_and_dry_run(self) -> None:
        _init_git_repo(self.repo, commit_env={**os.environ, "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"})

        r_clean = worktree_ops.create_worktree("T-CLEAN", repo_path=str(self.repo), trust_store_path=self.trust_store)
        r_dirty = worktree_ops.create_worktree("T-DIRTY", repo_path=str(self.repo), trust_store_path=self.trust_store)
        r_active = worktree_ops.create_worktree("T-ACTIVE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        r_recent = worktree_ops.create_worktree("T-RECENT", repo_path=str(self.repo), trust_store_path=self.trust_store)

        wt_clean = Path(r_clean["worktree_path"])
        wt_dirty = Path(r_dirty["worktree_path"])
        wt_active = Path(r_active["worktree_path"])
        wt_recent = Path(r_recent["worktree_path"])

        # Dirty worktree has uncommitted change
        (wt_dirty / "uncommitted.txt").write_text("work in progress\n", encoding="utf-8")

        # Unregistered orphan directory in .orch-worktrees
        wt_orphan = self.repo / ".orch-worktrees" / "T-ORPHAN"
        wt_orphan.mkdir(parents=True)
        (wt_orphan / "leftover.bin").write_bytes(b"L" * 16384)

        # Age T-CLEAN, T-DIRTY, T-ACTIVE, T-ORPHAN to 48h ago; keep T-RECENT fresh
        old_ts = time.time() - (48 * 3600)
        for p in (wt_clean, wt_dirty, wt_active, wt_orphan):
            os.utime(p, (old_ts, old_ts))

        listed = worktree_ops.list_task_worktrees(
            repo_path=str(self.repo),
            active_worktree_paths={str(wt_active)},
        )
        self.assertEqual(listed["status"], "success")
        by_id = {w["task_id"]: w for w in listed["worktrees"]}
        self.assertEqual(set(by_id.keys()), {"T-CLEAN", "T-DIRTY", "T-ACTIVE", "T-RECENT", "T-ORPHAN"})
        self.assertFalse(by_id["T-CLEAN"]["orphan"])
        self.assertFalse(by_id["T-CLEAN"]["dirty"])
        self.assertTrue(by_id["T-DIRTY"]["dirty"])
        self.assertTrue(by_id["T-ACTIVE"]["active"])
        self.assertTrue(by_id["T-ORPHAN"]["orphan"])
        self.assertGreater(by_id["T-ORPHAN"]["disk_bytes"], 0)

        # 1. Default dry_run=True deletes NOTHING
        dry = worktree_ops.reclaim_task_worktrees(
            repo_path=str(self.repo),
            max_age_hours=24.0,
            active_worktree_paths={str(wt_active)},
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["reclaimed"], [])
        self.assertEqual({c["task_id"] for c in dry["candidates"]}, {"T-CLEAN", "T-ORPHAN"})
        self.assertTrue(wt_clean.exists())
        self.assertTrue(wt_orphan.exists())

        # 2. dry_run=False, include_dirty=False reclaims T-CLEAN and T-ORPHAN only
        real_reclaim = worktree_ops.reclaim_task_worktrees(
            repo_path=str(self.repo),
            max_age_hours=24.0,
            dry_run=False,
            include_dirty=False,
            active_worktree_paths={str(wt_active)},
        )
        self.assertEqual({r["task_id"] for r in real_reclaim["reclaimed"]}, {"T-CLEAN", "T-ORPHAN"})
        self.assertFalse(wt_clean.exists())
        self.assertFalse(wt_orphan.exists())
        self.assertTrue(wt_dirty.exists())
        self.assertTrue(wt_active.exists())
        self.assertTrue(wt_recent.exists())
        self.assertTrue(self.repo.exists())

        # 3. include_dirty=True reclaims T-DIRTY, still protects T-ACTIVE and primary checkout
        dirty_reclaim = worktree_ops.reclaim_task_worktrees(
            repo_path=str(self.repo),
            max_age_hours=24.0,
            dry_run=False,
            include_dirty=True,
            active_worktree_paths={str(wt_active)},
        )
        self.assertEqual({r["task_id"] for r in dirty_reclaim["reclaimed"]}, {"T-DIRTY"})
        self.assertFalse(wt_dirty.exists())
        self.assertTrue(wt_active.exists())
        self.assertTrue((self.repo / "README.md").exists())

    def test_reclaim_holds_repo_lock_while_listing_and_deleting(self) -> None:
        _init_git_repo(self.repo)
        result = worktree_ops.create_worktree("T-LOCKED", repo_path=str(self.repo))
        worktree = Path(result["worktree_path"])
        lock_path = worktree.parent / ".reclaim.lock"
        list_worktrees = worktree_ops.list_task_worktrees
        reclaim_entry = worktree_ops._reclaim_single_worktree_entry

        def assert_locked(operation, *args, **kwargs):
            with lock_path.open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return operation(*args, **kwargs)

        with (
            mock.patch.object(
                worktree_ops, "list_task_worktrees",
                side_effect=lambda **kwargs: assert_locked(list_worktrees, **kwargs),
            ),
            mock.patch.object(
                worktree_ops, "_reclaim_single_worktree_entry",
                side_effect=lambda *args, **kwargs: assert_locked(reclaim_entry, *args, **kwargs),
            ),
        ):
            result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), max_age_hours=0, dry_run=False)
        self.assertEqual([entry["task_id"] for entry in result["reclaimed"]], ["T-LOCKED"], result)
        with lock_path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_reclaim_refuses_symlink_lock_file(self) -> None:
        _init_git_repo(self.repo)
        result = worktree_ops.create_worktree("T-LOCK-SYMLINK", repo_path=str(self.repo))
        worktree = Path(result["worktree_path"])
        target = self.tmp / "unrelated"
        target.touch()
        (worktree.parent / ".reclaim.lock").symlink_to(target)

        result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), max_age_hours=0, dry_run=False)
        self.assertEqual(result["status"], "error", result)
        self.assertTrue(worktree.is_dir())

    def test_run_git_disables_worktree_monitor_and_untracked_cache(self) -> None:
        _init_git_repo(self.repo)
        marker = self.repo / "monitor.touch"
        monitor = self.tmp / "fsmonitor"
        monitor.write_text('#!/bin/sh\ntouch monitor.touch\n', encoding="utf-8")
        monitor.chmod(0o700)
        subprocess.run(["git", "config", "core.fsmonitor", str(monitor)], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "core.untrackedCache", "true"], cwd=self.repo, check=True)
        subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, check=True, capture_output=True)
        self.assertTrue(marker.is_file(), "The configured monitor should run without the overrides")
        marker.unlink()

        result = worktree_ops._run_git(["status", "--porcelain"], self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())
        result = worktree_ops._run_git(["config", "--get", "core.untrackedCache"], self.repo)
        self.assertEqual(result.stdout.strip(), "false")

    def test_reuse_and_invalid_inputs_and_bad_config_cleanup(self) -> None:
        # Empty task_id
        self.assertEqual(worktree_ops.create_worktree("   ")["status"], "error")
        self.assertEqual(worktree_ops.cleanup_worktree("   ")["status"], "error")

        # Non-git directory
        non_git = self.tmp / "not_a_repo"
        non_git.mkdir()
        self.assertEqual(worktree_ops.create_worktree("T1", repo_path=str(non_git))["status"], "error")

        # Reuse existing worktree
        _init_git_repo(self.repo)
        first = worktree_ops.create_worktree("T-REUSE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        second = worktree_ops.create_worktree("T-REUSE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(first["status"], "success")
        self.assertEqual(second["status"], "success")
        self.assertTrue(second["reused"])
        self.assertEqual(first["worktree_path"], second["worktree_path"])

        # Malformed .agent-company.json blocks create_worktree (fail-closed),
        # but cleanup_worktree still succeeds with warning.
        (self.repo / ".agent-company.json").write_text('{"version": 1, "version": 1}', encoding="utf-8")
        bad_create = worktree_ops.create_worktree("T-BAD", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(bad_create["status"], "error")
        self.assertIn("Duplicate JSON key", bad_create["error"])

        ok_cleanup = worktree_ops.cleanup_worktree("T-REUSE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(ok_cleanup["status"], "success")
        self.assertTrue(ok_cleanup["cleaned"])
        self.assertTrue(any("Duplicate JSON key" in w for w in ok_cleanup["warnings"]))

    def test_cp_failure_fallback_walk_limit_and_shared_dir_cap(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text("f.txt\nd/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "ig"], cwd=self.repo, check=True)

        (self.repo / "f.txt").write_bytes(b"hello")
        (self.repo / "d").mkdir()
        (self.repo / "d" / "a.txt").write_bytes(b"world!")
        (self.repo / ".worktreeinclude").write_text("f.txt\nd\n", encoding="utf-8")

        # 1. APFS cp failure falls back cleanly to shutil and charges byte budget
        wt_fb = self.tmp / "wt_cp_fail"
        wt_fb.mkdir()
        budget = worktree_ops.WorktreeCopyBudget(max_bytes=1024, max_entries=100)
        with (
            mock.patch.object(worktree_ops, "_can_apfs_clone", return_value=True),
            mock.patch.object(worktree_ops, "_apfs_clone_file", return_value=("failed", "ENOTSUP")),
            mock.patch.object(worktree_ops, "_apfs_clone_dir", return_value=("failed", "ENOTSUP")),
        ):
            res = worktree_ops.apply_worktreeinclude(self.repo, wt_fb, budget=budget)
        methods = {c["path"]: c["method"] for c in res["copied"]}
        self.assertEqual(methods, {"f.txt": "copy", "d": "copy"})
        self.assertEqual(budget.used_bytes, 11)

        # 2. Walk limit exceeded skips directory with warning
        wt_walk = self.tmp / "wt_walk_limit"
        wt_walk.mkdir()
        walk_budget = worktree_ops.WorktreeCopyBudget(max_bytes=10**6, max_entries=100, max_walk=1)
        with mock.patch.object(worktree_ops, "_can_apfs_clone", return_value=False):
            walk_res = worktree_ops.apply_worktreeinclude(self.repo, wt_walk, budget=walk_budget)
        self.assertTrue(any("walk limit" in w for w in walk_res["warnings"]))
        self.assertFalse((wt_walk / "d").exists())

        # 3. shared_directories cap at 100 emits warning
        many_dirs = [f"cache_{i}" for i in range(105)]
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "worktree": {"shared_directories": many_dirs}}),
            encoding="utf-8",
        )
        cfg = worktree_ops.load_repo_config(self.repo)
        self.assertEqual(len(cfg["worktree"]["shared_directories"]), worktree_ops.MAX_SHARED_DIRECTORIES)
        self.assertTrue(any("100" in w for w in cfg["warnings"]))

    def test_shared_symlink_tampering_still_dirty_and_exact_orphan_reclaim(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "worktree": {"shared_directories": [".cache"]}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".gitignore", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "shared slash"], cwd=self.repo, check=True)
        (self.repo / ".cache").mkdir()

        created = worktree_ops.create_worktree("feat_v1", repo_path=str(self.repo), trust_store_path=self.trust_store)
        wt = Path(created["worktree_path"])
        # Legitimate shared symlink pointing to repo/.cache keeps worktree clean
        self.assertFalse(worktree_ops._is_worktree_dirty(wt))

        # Repointing .cache symlink elsewhere must immediately mark worktree dirty
        other = self.tmp / "other_dir"
        other.mkdir()
        (wt / ".cache").unlink()
        (wt / ".cache").symlink_to(other)
        self.assertTrue(worktree_ops._is_worktree_dirty(wt))

        # Replacing .cache with a real file must also mark worktree dirty
        (wt / ".cache").unlink()
        (wt / ".cache").write_text("rogue file\n", encoding="utf-8")
        self.assertTrue(worktree_ops._is_worktree_dirty(wt))

        # Reclaiming dotted orphan .orch-worktrees/feat.v1 (without task_ids filter too)
        # must remove feat.v1 and leave dirty sibling feat_v1 untouched
        orphan = self.repo / ".orch-worktrees" / "feat.v1"
        orphan.mkdir(parents=True)
        (orphan / "old.bin").write_bytes(b"X" * 1024)
        reclaimed = worktree_ops.reclaim_task_worktrees(
            repo_path=str(self.repo),
            max_age_hours=0.0,
            dry_run=False,
            include_dirty=False,
        )
        self.assertEqual([r["task_id"] for r in reclaimed["reclaimed"]], ["feat.v1"])
        self.assertFalse(orphan.exists())
        self.assertTrue(wt.exists())

    def test_security_orch_worktrees_and_worktree_dir_symlink_containment(self) -> None:
        _init_git_repo(self.repo)
        outside = self.tmp / "precious_outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("SAFE\n", encoding="utf-8")

        # 1. .orch-worktrees itself is a symlink -> fail-closed across all lifecycle functions
        (self.repo / ".orch-worktrees").symlink_to(outside)
        r_create = worktree_ops.create_worktree("T-SYM-BASE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(r_create["status"], "error")
        self.assertIn("symlink", r_create["error"].lower())

        r_clean = worktree_ops.cleanup_worktree("T-SYM-BASE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(r_clean["status"], "error")
        self.assertIn("symlink", r_clean["error"].lower())

        r_reclaim = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), max_age_hours=0.0, dry_run=False)
        self.assertEqual(r_reclaim["status"], "error")
        self.assertIn("symlink", r_reclaim["error"].lower())

        r_list = worktree_ops.list_task_worktrees(repo_path=str(self.repo))
        self.assertEqual(r_list["worktrees"], [])
        self.assertTrue(any("symlink" in w.lower() for w in r_list["warnings"]))
        self.assertTrue((outside / "keep.txt").exists())

        # 2. .orch-worktrees is real dir, but worktree_dir itself is a symlink -> refuse reuse & cleanup
        (self.repo / ".orch-worktrees").unlink()
        (self.repo / ".orch-worktrees").mkdir()
        wt_sym = self.repo / ".orch-worktrees" / "T-SYM-WT"
        wt_sym.symlink_to(outside)

        r_reuse = worktree_ops.create_worktree("T-SYM-WT", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(r_reuse["status"], "error")
        self.assertIn("symlink", r_reuse["error"].lower())

        r_clean_sym = worktree_ops.cleanup_worktree("T-SYM-WT", repo_path=str(self.repo), trust_store_path=self.trust_store)
        self.assertEqual(r_clean_sym["status"], "error")
        self.assertIn("symlink", r_clean_sym["error"].lower())
        self.assertTrue(wt_sym.is_symlink())
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "SAFE\n")

    def test_security_branch_injected_hooks_when_primary_has_none(self) -> None:
        _init_git_repo(self.repo)
        injected_setup = "echo INJECTED_SETUP > injected_setup.txt"
        injected_archive = f'echo INJECTED_ARCH > "{self.tmp / "injected_arch.txt"}"'

        # Pre-trust both hashes in trust store — feature branch adding hooks when primary has None
        # must STILL be blocked as skipped_trust_mismatch!
        worktree_ops.trust_hook(self.repo, "setup", injected_setup, trust_store_path=self.trust_store)
        worktree_ops.trust_hook(self.repo, "archive", injected_archive, trust_store_path=self.trust_store)

        subprocess.run(["git", "checkout", "-q", "-b", "feat/inject-hooks"], cwd=self.repo, check=True)
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "scripts": {"setup": injected_setup, "archive": injected_archive}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "inject hooks on branch"], cwd=self.repo, check=True)
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.repo, check=True)

        created = worktree_ops.create_worktree(
            "T-INJ-HOOK",
            base_branch="feat/inject-hooks",
            repo_path=str(self.repo),
            setup_policy="if_trusted",
            trust_store_path=self.trust_store,
        )
        self.assertEqual(created["status"], "success", created)
        self.assertEqual(created["setup_status"], "skipped_trust_mismatch")
        self.assertFalse((Path(created["worktree_path"]) / "injected_setup.txt").exists())

        cleaned = worktree_ops.cleanup_worktree(
            "T-INJ-HOOK",
            repo_path=str(self.repo),
            run_archive=True,
            trust_store_path=self.trust_store,
        )
        self.assertEqual(cleaned["status"], "success", cleaned)
        self.assertEqual(cleaned["archive_status"], "skipped_trust_mismatch")
        self.assertFalse((self.tmp / "injected_arch.txt").exists())

    def test_security_budget_caps_fifo_skip_toctou_dirty_failclosed_and_git_guards(self) -> None:
        _init_git_repo(self.repo)
        cfg_file = self.repo / ".agent-company.json"

        # 1. Hard upper bounds on budget config
        for bad in (
            '{"version": 1, "worktree": {"include_copy_budget_mb": 4097}}',
            '{"version": 1, "worktree": {"include_copy_budget_mb": 1e300}}',
            '{"version": 1, "worktree": {"include_max_entries": 100001}}',
        ):
            cfg_file.write_text(bad, encoding="utf-8")
            with self.assertRaises(worktree_ops.RepoConfigError):
                worktree_ops.load_repo_config(self.repo)
        cfg_file.unlink()

        # 2. Fallback copy does not overwrite/follow destination symlink, and FIFO does not hang copy
        (self.repo / ".gitignore").write_text("env.txt\nfifo_dir/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "ig"], cwd=self.repo, check=True)

        (self.repo / "env.txt").write_text("NEW_CONTENT\n", encoding="utf-8")
        fifo_dir = self.repo / "fifo_dir"
        fifo_dir.mkdir()
        (fifo_dir / "ok.txt").write_text("OK\n", encoding="utf-8")
        os.mkfifo(fifo_dir / "pipe.fifo")
        (self.repo / ".worktreeinclude").write_text("env.txt\nfifo_dir\n", encoding="utf-8")

        wt_safe = self.tmp / "wt_fifo_safe"
        wt_safe.mkdir()
        victim = self.tmp / "victim.txt"
        victim.write_text("ORIGINAL_VICTIM\n", encoding="utf-8")
        (wt_safe / "env.txt").symlink_to(victim)

        with mock.patch.object(worktree_ops, "_can_apfs_clone", return_value=False):
            res_inc = worktree_ops.apply_worktreeinclude(self.repo, wt_safe)
        self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL_VICTIM\n")
        self.assertTrue((wt_safe / "fifo_dir" / "ok.txt").exists())
        self.assertFalse(os.path.lexists(wt_safe / "fifo_dir" / "pipe.fifo"))
        self.assertEqual([c["path"] for c in res_inc["copied"]], ["fifo_dir"])

        # 3. _git_env scrubs GIT_* override vars and rejects option-like base_branch
        with mock.patch.dict(
            os.environ,
            {"GIT_DIR": "/tmp/evil", "GIT_WORK_TREE": "/tmp/evil", "GIT_INDEX_FILE": "/tmp/i", "GIT_COMMON_DIR": "/tmp/c"},
        ):
            g_env = worktree_ops._git_env()
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            self.assertNotIn(k, g_env)

        bad_ref = worktree_ops.create_worktree(
            "T-OPT-INJ",
            base_branch="--orphan",
            repo_path=str(self.repo),
            trust_store_path=self.trust_store,
        )
        self.assertEqual(bad_ref["status"], "error")
        self.assertIn("base_branch", bad_ref["error"])

        # 4. _is_worktree_dirty fails closed (True) on live worktree timeout / git error
        wt_live_res = worktree_ops.create_worktree("T-LIVE-FAIL", repo_path=str(self.repo), trust_store_path=self.trust_store)
        wt_live = Path(wt_live_res["worktree_path"])
        self.assertFalse(worktree_ops._is_worktree_dirty(wt_live))
        with mock.patch.object(
            worktree_ops,
            "_run_git",
            side_effect=subprocess.TimeoutExpired(["git", "status"], 30.0),
        ):
            self.assertTrue(worktree_ops._is_worktree_dirty(wt_live))
        with mock.patch.object(
            worktree_ops,
            "_run_git",
            return_value=subprocess.CompletedProcess(["git", "status"], 128, b"", b"index locked"),
        ):
            self.assertTrue(worktree_ops._is_worktree_dirty(wt_live))

        # 5. verify_git_scope handles Unicode/spaced shared_directories via -z and never reads postiz.env on error
        import tools

        (self.repo / ".gitignore").write_text("bộ nhớ đệm/\n", encoding="utf-8")
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "worktree": {"shared_directories": ["bộ nhớ đệm"]}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", ".gitignore", ".agent-company.json"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "unicode shared"], cwd=self.repo, check=True)
        (self.repo / "bộ nhớ đệm").mkdir()

        wt_uni_res = worktree_ops.create_worktree("T-UNI-SCOPE", repo_path=str(self.repo), trust_store_path=self.trust_store)
        wt_uni = Path(wt_uni_res["worktree_path"])
        scope_uni = tools.verify_git_scope([], worktree_path=str(wt_uni))
        self.assertTrue(scope_uni["in_scope"], scope_uni)

        with (
            mock.patch.object(tools.subprocess, "run", side_effect=OSError("boom")),
            mock.patch.object(tools, "_current_postiz_api_key", side_effect=AssertionError("must not read postiz.env")),
        ):
            err_scope = tools.verify_git_scope([], worktree_path=str(wt_uni))
        self.assertEqual(err_scope["status"], "error")


if __name__ == "__main__":
    unittest.main()
