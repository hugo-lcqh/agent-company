"""Regression tests for task worktree reclaim and trusted hook checks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from lib import worktree_ops


class WorktreeReviewFixesTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "CREW_RUNS_DIR": str(self.tmp / "runs"),
            "CREW_LEDGER_DB": str(self.tmp / "runs" / "ledger.sqlite"),
            "CREW_TRUSTED_HOOKS_PATH": str(self.tmp / "runs" / "trusted_hooks.json"),
        }))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.email", "worktree@example.com")
        self.git(self.repo, "config", "user.name", "Worktree Test")
        self.git(self.repo, "commit", "--allow-empty", "-m", "initial", old_commit=True)

    def git(self, cwd: Path, *args: str, old_commit: bool = False) -> str:
        git_env = {**os.environ, "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"} if old_commit else None
        return subprocess.run(
            ["git", *args], cwd=cwd, env=git_env, check=True, capture_output=True, text=True, timeout=30,
        ).stdout.strip()

    def create(self, task_id: str, **kwargs) -> tuple[Path, dict]:
        result = worktree_ops.create_worktree(task_id, repo_path=str(self.repo), **kwargs)
        self.assertEqual(result["status"], "success", result)
        return Path(result["worktree_path"]), result

    def list_worktrees(self) -> dict[str, dict]:
        result = worktree_ops.list_task_worktrees(repo_path=str(self.repo))
        self.assertEqual(result["status"], "success", result)
        return {entry["task_id"]: entry for entry in result["worktrees"]}

    def set_old_mtime(self, path: Path) -> None:
        old_time = time.time() - 48 * 3600
        os.utime(path, (old_time, old_time))

    def test_reclaim_protects_unique_commits_until_merged_or_explicitly_included(self) -> None:
        for task_id, include_unmerged in (("merge", False), ("force", True)):
            with self.subTest(task_id=task_id):
                worktree, _ = self.create(task_id)
                self.git(worktree, "commit", "--allow-empty", "-m", task_id, old_commit=True)
                self.set_old_mtime(worktree)
                branch = f"refs/heads/orch/{task_id}"
                tip = self.git(worktree, "rev-parse", "HEAD")
                self.assertEqual(self.list_worktrees()[task_id]["unmerged_commits"], 1)

                result = worktree_ops.reclaim_task_worktrees(
                    repo_path=str(self.repo), dry_run=False, include_dirty=True,
                )
                self.assertEqual(result["reclaimed"], [], result)
                self.assertEqual(result["skipped"], [
                    {"task_id": task_id, "path": str(worktree), "reason": "unmerged_commits"},
                ])
                self.assertTrue(worktree.is_dir())
                self.assertEqual(self.git(self.repo, "rev-parse", branch), tip)

                if not include_unmerged:
                    self.git(self.repo, "merge", "--ff-only", branch)
                    self.assertEqual(self.list_worktrees()[task_id]["unmerged_commits"], 0)
                result = worktree_ops.reclaim_task_worktrees(
                    repo_path=str(self.repo), dry_run=False, include_unmerged=include_unmerged,
                )
                self.assertEqual([entry["task_id"] for entry in result["reclaimed"]], [task_id], result)
                self.assertFalse(worktree.exists())
                self.assertEqual(self.git(self.repo, "branch", "--list", f"orch/{task_id}"), "")

    def test_reclaim_preserves_shared_tip_when_the_other_task_branch_is_deleted(self) -> None:
        first, _ = self.create("first")
        self.git(first, "commit", "--allow-empty", "-m", "shared commit", old_commit=True)
        second, _ = self.create("second", base_branch="orch/first")
        for worktree in (first, second):
            self.set_old_mtime(worktree)
        self.assertEqual([entry["unmerged_commits"] for entry in self.list_worktrees().values()], [0, 0])

        result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), dry_run=False)
        self.assertEqual([entry["task_id"] for entry in result["reclaimed"]], ["first"], result)
        self.assertEqual(result["skipped"], [
            {"task_id": "second", "path": str(second), "reason": "unmerged_commits"},
        ])
        self.assertTrue(second.is_dir())

    def test_reclaim_uses_recent_head_commit_even_when_worktree_mtime_is_old(self) -> None:
        worktree, _ = self.create("recent")
        self.git(worktree, "commit", "--allow-empty", "-m", "recent head")
        self.git(self.repo, "merge", "--ff-only", "orch/recent")
        self.set_old_mtime(worktree)

        entry = self.list_worktrees()["recent"]
        self.assertEqual(entry["unmerged_commits"], 0)
        self.assertLess(entry["age_hours"], 1)
        result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), dry_run=False)
        self.assertEqual(result["skipped"], [
            {"task_id": "recent", "path": str(worktree), "reason": "too_recent"},
        ])
        self.assertTrue(worktree.is_dir())

    def test_reclaim_preview_excludes_detached_worktree_with_unique_commit(self) -> None:
        worktree, _ = self.create("detached")
        self.git(worktree, "checkout", "--detach")
        self.git(worktree, "commit", "--allow-empty", "-m", "detached commit", old_commit=True)
        self.set_old_mtime(worktree)
        head = self.git(worktree, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.repo, "for-each-ref", f"--contains={head}"), "")

        preview = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo))
        self.assertEqual(preview["status"], "success", preview)
        self.assertEqual(preview["candidates"], [], preview)
        self.assertEqual(preview["skipped"], [
            {"task_id": "detached", "path": str(worktree), "reason": "unmerged_commits"},
        ])

    def test_reclaim_fails_closed_when_checkout_head_cannot_be_read(self) -> None:
        worktree, _ = self.create("broken-head")
        (worktree / ".git").write_text("missing gitdir pointer\n")
        self.set_old_mtime(worktree)

        self.assertGreater(self.list_worktrees()["broken-head"]["unmerged_commits"], 0)
        result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), dry_run=False)
        self.assertEqual(result["skipped"], [
            {"task_id": "broken-head", "path": str(worktree), "reason": "unmerged_commits"},
        ])
        self.assertTrue(worktree.is_dir())

    def test_reclaim_preserves_metadata_for_missing_detached_checkout_with_unique_commit(self) -> None:
        worktree, _ = self.create("missing")
        self.git(worktree, "checkout", "--detach")
        self.git(worktree, "commit", "--allow-empty", "-m", "keep detached commit", old_commit=True)
        shutil.rmtree(worktree)
        self.git(self.repo, "config", "gc.worktreePruneExpire", "now")
        safe, _ = self.create("reclaimable")
        self.set_old_mtime(safe)

        result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), dry_run=False)
        self.assertEqual([entry["task_id"] for entry in result["reclaimed"]], ["reclaimable"], result)
        self.assertEqual(result["skipped"], [
            {"task_id": "missing", "path": str(worktree), "reason": "unmerged_commits"},
        ])
        self.assertEqual(self.list_worktrees()["missing"]["unmerged_commits"], 1)

    def test_reclaim_protects_commit_reachable_only_from_remote_tracking_ref(self) -> None:
        worktree, _ = self.create("remote-only")
        self.git(worktree, "commit", "--allow-empty", "-m", "remote only", old_commit=True)
        self.git(self.repo, "update-ref", "refs/remotes/origin/feature", self.git(worktree, "rev-parse", "HEAD"))
        self.set_old_mtime(worktree)

        self.assertEqual(self.list_worktrees()["remote-only"]["unmerged_commits"], 1)
        result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), dry_run=False)
        self.assertEqual(result["skipped"], [
            {"task_id": "remote-only", "path": str(worktree), "reason": "unmerged_commits"},
        ])
        self.assertTrue(worktree.is_dir())

        self.git(self.repo, "tag", "keep-feature", "refs/remotes/origin/feature")
        self.assertEqual(self.list_worktrees()["remote-only"]["unmerged_commits"], 0)

    def test_reclaim_rechecks_untracked_files_after_listing(self) -> None:
        worktree, _ = self.create("new-draft")
        self.set_old_mtime(worktree)
        draft = worktree / "draft.txt"
        list_worktrees = worktree_ops.list_task_worktrees

        def list_before_edit(**kwargs):
            listing = list_worktrees(**kwargs)
            draft.write_text("work in progress\n")
            return listing

        with mock.patch.object(worktree_ops, "list_task_worktrees", side_effect=list_before_edit):
            result = worktree_ops.reclaim_task_worktrees(repo_path=str(self.repo), dry_run=False)
        self.assertEqual(result["skipped"], [
            {"task_id": "new-draft", "path": str(worktree), "reason": "dirty"},
        ])
        self.assertEqual(draft.read_text(), "work in progress\n")

    def test_if_trusted_setup_requires_head_reachable_from_the_primary_checkout(self) -> None:
        setup = "sh scripts/setup.sh"
        (self.repo / ".agent-company.json").write_text(json.dumps({"version": 1, "scripts": {"setup": setup}}))
        script_path = self.repo / "scripts" / "setup.sh"
        script_path.parent.mkdir()
        script_path.write_text("echo primary > SETUP_RAN\n")
        self.git(self.repo, "add", ".agent-company.json", "scripts/setup.sh")
        self.git(self.repo, "commit", "-m", "configure setup")
        worktree_ops.trust_hook(self.repo, "setup", setup)

        self.git(self.repo, "checkout", "-b", "feature")
        script_path.write_text("echo feature > SETUP_RAN\n")
        self.git(self.repo, "commit", "-am", "change setup script")
        self.git(self.repo, "checkout", "main")
        worktree, result = self.create("feature", base_branch="feature", setup_policy="if_trusted")
        self.assertEqual(result["setup_status"], "skipped_trust_mismatch", result)
        self.assertTrue(any("ancestor" in warning for warning in result["warnings"]))
        self.assertFalse((worktree / "SETUP_RAN").exists())

        primary_worktree, result = self.create("primary", setup_policy="if_trusted")
        self.assertEqual(result["setup_status"], "ok", result)
        self.assertEqual((primary_worktree / "SETUP_RAN").read_text().strip(), "primary")

    def test_archive_checks_approval_ancestry_and_worktree_changes(self) -> None:
        marker = self.tmp / "ARCHIVE_RAN"
        archive = f'echo ran > "{marker}"'
        (self.repo / ".agent-company.json").write_text(json.dumps({"version": 1, "scripts": {"archive": archive}}))
        (self.repo / "tracked.txt").write_text("clean\n")
        self.git(self.repo, "add", ".agent-company.json", "tracked.txt")
        self.git(self.repo, "commit", "-m", "configure archive")

        self.create("unapproved")
        result = worktree_ops.cleanup_worktree("unapproved", repo_path=str(self.repo), run_archive=True)
        self.assertEqual(result["archive_status"], "skipped_untrusted", result)
        self.assertFalse(marker.exists())

        explicit, _ = self.create("explicit")
        self.git(explicit, "commit", "--allow-empty", "-m", "ahead of primary")
        result = worktree_ops.cleanup_worktree(
            "explicit", repo_path=str(self.repo), run_archive=True, trust_archive=True,
        )
        self.assertEqual(result["archive_status"], "skipped_trust_mismatch", result)
        self.assertTrue(any("ancestor" in warning for warning in result["warnings"]))
        self.assertFalse(marker.exists())

        worktree_ops.trust_hook(self.repo, "archive", archive)
        for task_id, change in (
            ("unmerged", "ancestor"),
            ("dirty", "tracked changes"),
            ("untracked", "untracked files"),
            ("merged", None),
        ):
            with self.subTest(task_id=task_id):
                worktree, _ = self.create(task_id)
                if task_id == "dirty":
                    (worktree / "tracked.txt").write_text("dirty\n")
                    self.git(worktree, "add", "tracked.txt")
                elif task_id == "untracked":
                    (worktree / "untracked.txt").write_text("work in progress\n")
                else:
                    self.git(worktree, "commit", "--allow-empty", "-m", task_id)
                if task_id == "merged":
                    self.git(self.repo, "merge", "--ff-only", "orch/merged")
                    self.git(self.repo, "commit", "--allow-empty", "-m", "advance primary")

                result = worktree_ops.cleanup_worktree(task_id, repo_path=str(self.repo), run_archive=True)
                if change:
                    self.assertEqual(result["archive_status"], "skipped_trust_mismatch", result)
                    self.assertTrue(any(change in warning for warning in result["warnings"]))
                    self.assertFalse(marker.exists())
                else:
                    self.assertEqual(result["archive_status"], "ok", result)
                    self.assertEqual(marker.read_text().strip(), "ran")
