"""Quality control and orchestration tools for Omnigent company agents.

Provides git worktree management, verification gates, and handoff manifest validation
for autonomous agent pipelines.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_COMPANY_DIR = str(Path(__file__).resolve().parent)
if _COMPANY_DIR in sys.path:
    sys.path.remove(_COMPANY_DIR)
sys.path.insert(0, _COMPANY_DIR)

from lib import acceptance as _acceptance
from lib import approvals as _approvals
from lib import engine_health as _engine_health  # noqa: E402
from lib import gate_checks as _gate_checks  # noqa: E402
from lib import memory_guard as _memory_guard  # noqa: E402
from lib import run_ledger as _run_ledger  # noqa: E402
from lib import test_results as _test_results
from lib import worktree_ops as _worktree_ops  # noqa: E402

WORKER_SAFE_TOOLS: frozenset[str] = frozenset(
    {
        "verify_git_scope",
        "validate_handoff_manifest",
        "check_memory_hygiene",
        "quote_untrusted_text",
        "list_task_worktrees",
    }
)

# Gates stay callable from a worker's own CLI (they run inside its sandbox); they are only kept off the
# MCP worker profile, because the MCP server runs outside any worker sandbox.
WORKER_CLI_ONLY_TOOLS: frozenset[str] = frozenset({"run_engineering_gate", "run_marketing_gate"})

DISPATCHER_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_postiz_channels",
        "upload_postiz_asset",
        "publish_to_postiz",
        "list_postiz_posts",
        "edit_postiz_post",
        "create_task_worktree",
        "cleanup_task_worktree",
        "reclaim_task_worktrees",
        "resolve_decision_gate",
        "create_decision_gate",
        "append_memory_note",
        "audit_secret_hygiene",
        "list_needs_you",
        "list_runs_status",
        "get_engine_health",
    }
)


def is_worker_env() -> bool:
    """Return whether CREW_WORKER is nonempty and different from '0'."""
    return os.environ.get("CREW_WORKER", "") not in ("", "0")


def _deny_if_worker(tool_name: str) -> dict[str, Any] | None:
    """Fail-closed guard blocking dispatcher-only tools inside worker processes."""
    if is_worker_env():
        return {
            "status": "error",
            "error": f"Permission denied for worker (CREW_WORKER=1): {tool_name}",
        }
    return None


def _read_ledger_worktree_context(
    repo_path: str | None = None,
    include_repos: bool = False,
) -> tuple[set[str], list[str]]:
    """Best-effort read of active worktrees and known repos without ever creating a new DB file."""
    try:
        ledger_db = _run_ledger.resolve_ledger_db_path(None)
        if not ledger_db.is_file():
            return set(), []
        ledger = _run_ledger.RunLedger(ledger_db)
        active = ledger.list_active_worktree_paths(repo_path=None if include_repos else repo_path)
        repos = ledger.list_known_repo_paths() if include_repos else []
        return active, repos
    except (sqlite3.Error, OSError, ValueError):
        return set(), []


def create_task_worktree(
    task_id: str,
    base_branch: str = "main",
    repo_path: str = ".",
    setup_policy: str = "skip",
    trust_setup: bool = False,
) -> dict[str, Any]:
    """Create an ephemeral git worktree at .orch-worktrees/<task_id>.

    Isolates agent file modifications from the main workspace so parallel
    agents can work concurrently without workspace collisions or 'project busy' locks.
    Applies repo config (`shared_directories`), `.worktreeinclude` (APFS clone-copy
    with fallback & copy budget), and optional trusted `scripts.setup` hook.

    :param task_id: Unique task identifier (alphanumeric, dashes, underscores).
    :param base_branch: The source branch or commit to branch off from (default: 'main').
    :param repo_path: Path to the target git repository (default: '.').
    :param setup_policy: Setup hook policy: 'skip' (default), 'if_trusted', or 'run'.
    :param trust_setup: When setup_policy='run', persist SHA-256 trust for the setup script.
    :returns: Dictionary with execution status, worktree path, branch name, and setup details.
    """
    if (denied := _deny_if_worker("create_task_worktree")) is not None:
        return denied
    return _worktree_ops.create_worktree(
        task_id=task_id,
        base_branch=base_branch,
        repo_path=repo_path,
        setup_policy=setup_policy,
        trust_setup=trust_setup,
    )


def cleanup_task_worktree(
    task_id: str,
    repo_path: str = ".",
    run_archive: bool = False,
    delete_branch: bool = True,
    force: bool = True,
) -> dict[str, Any]:
    """Clean up and remove an ephemeral git worktree at .orch-worktrees/<task_id>.

    Safely unlinks configured `shared_directories` symlinks before removing the worktree,
    optionally executes `scripts.archive` when `run_archive=True`, and prunes git references.

    :param task_id: Unique task identifier of the worktree to clean up.
    :param repo_path: Path to the target git repository (default: '.').
    :param run_archive: Whether to execute `scripts.archive` before deletion (default: False).
    :param delete_branch: Whether to delete the `orch/<task_id>` branch (default: True).
    :param force: Force worktree and branch removal (default: True).
    :returns: Dictionary with cleanup status and details.
    """
    if (denied := _deny_if_worker("cleanup_task_worktree")) is not None:
        return denied
    return _worktree_ops.cleanup_worktree(
        task_id=task_id,
        repo_path=repo_path,
        run_archive=run_archive,
        delete_branch=delete_branch,
        force=force,
    )


def list_task_worktrees(
    repo_path: str | None = ".",
    scan_roots: list[str] | None = None,
    include_ledger_repos: bool = False,
) -> dict[str, Any]:
    """List task worktrees under `.orch-worktrees/*` with orphan, dirty, age, and disk usage.

    :param repo_path: Path to a git repository to inspect (default: '.', None to scan only scan_roots).
    :param scan_roots: Optional directories containing git repositories to scan.
    :param include_ledger_repos: Also include repositories recorded in the SQLite Run Ledger (default: False).
    :returns: Dictionary with worktree list, orphan/dirty counts, and disk usage totals.
    """
    if is_worker_env():
        include_ledger_repos = False
        scan_roots = None
        if repo_path is None:
            repo_path = "."
        active_paths: set[str] = set()
        ledger_repos: list[str] = []
    else:
        active_paths, ledger_repos = _read_ledger_worktree_context(
            repo_path=repo_path,
            include_repos=include_ledger_repos,
        )
    effective_scan_roots = list(scan_roots) if scan_roots else []
    if include_ledger_repos and ledger_repos:
        seen = {str(Path(r).expanduser()) for r in effective_scan_roots}
        for repo in ledger_repos:
            if Path(repo).is_dir() and repo not in seen:
                effective_scan_roots.append(repo)
                seen.add(repo)
    return _worktree_ops.list_task_worktrees(
        repo_path=repo_path,
        scan_roots=effective_scan_roots or None,
        include_ledger_repos=include_ledger_repos,
        active_worktree_paths=active_paths,
    )


def reclaim_task_worktrees(
    repo_path: str = ".",
    max_age_hours: float = 24.0,
    dry_run: bool = True,
    include_dirty: bool = False,
    task_ids: list[str] | None = None,
    *,
    include_unmerged: bool = False,
) -> dict[str, Any]:
    """Reclaim stale or orphaned task worktrees under `.orch-worktrees/*`.

    Defaults to `dry_run=True` and skips dirty worktrees and worktrees with unmerged commits.
    Never removes the primary checkout or worktrees attached to active tasks in the Run Ledger.

    :param repo_path: Path to the target git repository (default: '.').
    :param max_age_hours: Minimum age in hours before a worktree is eligible (default: 24.0).
    :param dry_run: Preview candidates without deleting anything (default: True).
    :param include_dirty: Allow reclaiming worktrees with uncommitted changes (default: False).
    :param task_ids: Optional list of specific task IDs to filter candidates.
    :param include_unmerged: Allow reclaiming worktrees with unmerged commits (default: False).
    :returns: Dictionary with candidates, reclaimed/skipped lists, and byte totals.
    """
    if (denied := _deny_if_worker("reclaim_task_worktrees")) is not None:
        return denied
    if not isinstance(include_unmerged, bool):
        return {"status": "error", "error": "include_unmerged must be a boolean."}
    active_paths, _ = _read_ledger_worktree_context(repo_path=repo_path, include_repos=False)
    return _worktree_ops.reclaim_task_worktrees(
        repo_path=repo_path,
        max_age_hours=max_age_hours,
        dry_run=dry_run,
        include_dirty=include_dirty,
        task_ids=task_ids,
        include_unmerged=include_unmerged,
        active_worktree_paths=active_paths,
    )


def verify_git_scope(allowed_files: list[str], worktree_path: str = ".") -> dict[str, Any]:
    """Verify that changes made in the git worktree match the declared allowed scope.

    Runs `git status --porcelain` to identify modified/added/deleted files and checks
    for undeclared file changes or hallucinations outside scope.

    :param allowed_files: List of file paths authorized for modification.
    :param worktree_path: Target directory of the repository/worktree (default: '.').
    :returns: Verification results including mismatch status, changed files, and violations.
    """
    target_path = Path(worktree_path).resolve()
    if not target_path.exists():
        return {"status": "error", "error": f"Worktree path does not exist: {worktree_path}"}

    try:
        status_res = _gate_checks._run_git(
            ["status", "--porcelain", "-z", "--untracked-files=all"], target_path
        )

        if status_res.returncode != 0:
            err_msg = status_res.stderr.decode("utf-8", errors="replace").strip()
            return {"status": "error", "error": f"git status failed: {err_msg}"}

        valid_shared_symlinks: set[str] | None = None
        modified_files: list[str] = []
        tokens = [tok for tok in status_res.stdout.split(b"\0") if tok]
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) < 4:
                continue
            xy = entry[:2].decode("ascii", errors="replace")
            file_part = entry[3:].decode("utf-8", errors="replace")
            if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                # In porcelain -z, rename/copy emits new_path followed by NUL + orig_path
                idx += 1
            cleaned_file = file_part.strip()
            if not cleaned_file:
                continue
            if xy == "??":
                if valid_shared_symlinks is None:
                    valid_shared_symlinks = _worktree_ops.get_valid_shared_directory_symlinks(target_path)
                norm_candidate = _worktree_ops.normalize_relative_path(cleaned_file)
                if norm_candidate in valid_shared_symlinks:
                    continue
            modified_files.append(cleaned_file)

        normalized_allowed = {
            os.path.normpath(p).lstrip("./") for p in allowed_files if isinstance(p, str) and p.strip()
        }
        normalized_modified = {os.path.normpath(p).lstrip("./") for p in modified_files}

        violations = sorted(list(normalized_modified - normalized_allowed))
        unmodified_allowed = sorted(list(normalized_allowed - normalized_modified))
        in_scope = len(violations) == 0

        return {
            "status": "verified" if in_scope else "mismatch",
            "in_scope": in_scope,
            "total_modified": len(normalized_modified),
            "modified_files": sorted(list(normalized_modified)),
            "allowed_files": sorted(list(normalized_allowed)),
            "violations": violations,
            "unmodified_allowed": unmodified_allowed,
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def _write_engineering_gate_log_to_runs(target_path: Path, content: str) -> Path:
    """Write engineering gate log under CREW_RUNS_DIR/logs with 0o700 dir and 0o600 file."""
    env_runs = os.environ.get("CREW_RUNS_DIR", "").strip()
    runs_dir = Path(env_runs).expanduser() if env_runs else Path.home() / ".cache" / "company-runs"
    logs_dir = runs_dir / "logs"

    _memory_guard._check_no_symlink_ancestors(logs_dir, label="Engineering gate logs directory")
    _memory_guard._reject_symlink(logs_dir, "Engineering gate logs directory")

    abs_logs = Path(os.path.abspath(str(logs_dir)))
    to_create: list[Path] = []
    probe = abs_logs
    while not os.path.lexists(probe) and probe != probe.parent:
        to_create.append(probe)
        probe = probe.parent
    to_create.reverse()
    for new_dir in to_create:
        try:
            os.mkdir(new_dir, 0o700)
        except FileExistsError:
            pass
        st_dir = os.lstat(new_dir)
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
            raise ValueError(f"Engineering gate logs path is not a directory: {new_dir}")
        os.chmod(new_dir, 0o700)

    st_logs = os.lstat(abs_logs)
    if stat.S_ISLNK(st_logs.st_mode) or not stat.S_ISDIR(st_logs.st_mode):
        raise ValueError(f"Engineering gate logs path is not a directory: {abs_logs}")
    if stat.S_IMODE(st_logs.st_mode) != 0o700:
        os.chmod(abs_logs, 0o700)

    slug = _memory_guard.compute_repo_slug(target_path)
    filename = f"eng-gate-{slug}-{int(time.time())}-{os.getpid()}-{secrets.token_hex(4)}.log"
    log_path = abs_logs / filename
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    payload = content.encode("utf-8")
    fd = os.open(str(log_path), flags, 0o600)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            written += os.write(fd, view[written:])
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return log_path


def _build_scrubbed_gate_env() -> dict[str, str]:
    """Return scrubbed subprocess environment for engineering/marketing gate execution."""
    env = _gate_checks.build_gate_env()
    if is_worker_env():
        env["CREW_WORKER"] = "1"
    return env


def run_engineering_gate(
    test_command: str,
    worktree_path: str = ".",
    run_static_gates: bool = True,
    write_log_to_runs: bool = False,
    allow_repo_gate_commands: bool = False,
) -> dict[str, Any]:
    """Execute unit tests, linter (ruff), security scan (bandit), and static gates as dispatcher.

    Runs commands independently in a scrubbed environment and writes redacted test logs to
    `tests.log` (or under `CREW_RUNS_DIR/logs/` when `write_log_to_runs=True` so `git status`
    stays clean).

    :param test_command: Test execution command, e.g., 'pytest tests/unit'.
    :param worktree_path: Target directory where code resides (default: '.').
    :param run_static_gates: Run git-diff secret scan, line budget, and ratchet checks (default: True).
    :param write_log_to_runs: Write log to CREW_RUNS_DIR/logs instead of worktree/tests.log (default: False).
    :param allow_repo_gate_commands: Allow untrusted repo ratchet commands from .agent-company.json (default: False).
    :returns: Test, linter, security, and static gate status along with log file location.
    """
    if not isinstance(test_command, str) or not test_command.strip():
        raise ValueError("dispatcher must supply a non-empty test command")
    target_path = Path(worktree_path).resolve()
    log_file = target_path / "tests.log"
    logs: list[str] = []
    gate_env = _build_scrubbed_gate_env()

    test_state = "failed"
    tests_passed = False
    linter_passed = None
    security_passed = None
    bandit_passed = None

    # 1. Run Unit Tests
    logs.append(f"=== 1. Test Command: {test_command} ===")
    try:
        test_res = subprocess.run(
            test_command,
            shell=True,
            cwd=str(target_path),
            env=gate_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if test_res.returncode == 0:
            argv = shlex.split(test_command)
            if argv:
                test_state, reason = _test_results.verdict(argv, test_res.stdout + "\n" + test_res.stderr)
                logs.append("Verification: " + reason)
        tests_passed = test_state == "passed"
        logs.append(test_res.stdout)
        if test_res.stderr:
            logs.append("[STDERR]\n" + test_res.stderr)
        logs.append(f"Exit code: {test_res.returncode}\n")
    except Exception as exc:
        logs.append(f"Exception running test_command: {exc}\n")

    # 2. Run Ruff Linter if available
    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        logs.append("=== 2. Linter (ruff check) ===")
        try:
            ruff_res = subprocess.run(
                [ruff_bin, "check", "."],
                cwd=str(target_path),
                env=gate_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            linter_passed = ruff_res.returncode == 0
            logs.append(ruff_res.stdout)
            if ruff_res.stderr:
                logs.append("[STDERR]\n" + ruff_res.stderr)
            logs.append(f"Exit code: {ruff_res.returncode}\n")
        except Exception as exc:
            linter_passed = False
            logs.append(f"Exception running ruff: {exc}\n")
    else:
        logs.append("=== 2. Linter: ruff not installed in PATH, skipped ===\n")

    # 3. Run Bandit Security Audit if available
    bandit_bin = shutil.which("bandit")
    if bandit_bin:
        logs.append("=== 3. Security Audit (bandit) ===")
        try:
            bandit_res = subprocess.run(
                [bandit_bin, "-r", ".", "-ll", "-q"],
                cwd=str(target_path),
                env=gate_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            security_passed = bandit_res.returncode == 0
            logs.append(bandit_res.stdout)
            if bandit_res.stderr:
                logs.append("[STDERR]\n" + bandit_res.stderr)
            logs.append(f"Exit code: {bandit_res.returncode}\n")
        except Exception as exc:
            security_passed = False
            logs.append(f"Exception running bandit: {exc}\n")
    else:
        logs.append("=== 3. Security Audit: bandit not installed in PATH, skipped ===\n")

    bandit_passed = security_passed
    # 4. Run Static Gates BEFORE writing log files into worktree_path
    static_gates: dict[str, Any] | None = None
    static_passed = True
    if run_static_gates:
        logs.append("=== 4. Static Gates (secret_scan / line_budget / ratchets) ===")
        try:
            static_gates = _gate_checks.run_static_gates(
                str(target_path),
                allow_repo_commands=bool(allow_repo_gate_commands),
            )
            static_passed = bool(static_gates.get("passed"))
            secret_scan = static_gates.get("secret_scan")
            if isinstance(secret_scan, dict) and not secret_scan.get("passed", True):
                security_passed = False
            logs.append(json.dumps(static_gates, ensure_ascii=False))
        except Exception as exc:
            static_passed = False
            security_passed = False
            static_gates = {"passed": False, "error": str(exc)}
            logs.append(f"Exception running static_gates: {exc}\n")

    full_log_content = _gate_checks.redact_secrets_in_text("\n".join(logs))
    file_log_payload = full_log_content + ("\n" if full_log_content else "")
    if write_log_to_runs:
        try:
            log_file = _write_engineering_gate_log_to_runs(target_path, file_log_payload)
        except Exception as exc:
            logs.append(f"Exception writing gate log to runs dir: {exc}\n")
            full_log_content = _gate_checks.redact_secrets_in_text("\n".join(logs))
    else:
        try:
            log_file.write_text(file_log_payload, encoding="utf-8")
        except Exception:
            pass

    def outcome(value):
        return "skipped" if value is None else "passed" if value else "failed"

    checks = {"tests": test_state, "ruff": outcome(linter_passed), "bandit": outcome(bandit_passed),
              "static": outcome(static_passed) if run_static_gates else "not_run"}
    all_passed = tests_passed and "failed" not in checks.values()

    return {
        "status": "passed" if all_passed else "failed" if "failed" in checks.values() else "unverified",
        "checks": checks,
        "fully_verified": set(checks.values()) == {"passed"},
        "tests_passed": tests_passed,
        "linter_passed": linter_passed,
        "security_passed": security_passed,
        "test_command": test_command,
        "log_path": str(log_file),
        "log_preview": full_log_content[:2000],
        "static_gates": static_gates,
    }


def run_marketing_gate(post_path: str) -> dict[str, Any]:
    """Validate Markdown post structure, SEO requirements, and self-contained assets.

    Checks:
    - Heading hierarchy (H1 present, H2 present)
    - URL slug format (kebab-case)
    - Meta description length (50-160 chars)
    - Self-contained SVG/HTML (no external calls like http/https)
    - Optional repo check script: `checks/check_posts.py`

    :param post_path: Path to the markdown file to evaluate.
    :returns: Validation outcome, list of detected issues, and quality score.
    """
    file_path = Path(post_path).resolve()
    if not file_path.exists() or not file_path.is_file():
        return {
            "status": "failed",
            "seo_passed": False,
            "self_contained_passed": False,
            "issues": [f"File not found: {post_path}"],
        }

    issues: list[str] = []
    content = file_path.read_text(encoding="utf-8", errors="replace")

    # 1. Heading check
    has_h1 = bool(re.search(r"^#\s+[^\n]+", content, re.MULTILINE))
    has_h2 = bool(re.search(r"^##\s+[^\n]+", content, re.MULTILINE))
    if not has_h1:
        issues.append("Missing H1 title heading (# Title)")
    if not has_h2:
        issues.append("Missing at least one H2 section heading (## Section)")

    # 2. Slug check
    stem = file_path.stem
    slug_match = re.search(r"^slug:\s*([^\n\r]+)", content, re.MULTILINE)
    slug = slug_match.group(1).strip().strip("'\"") if slug_match else stem
    if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", slug):
        issues.append(f"Invalid slug format: '{slug}'. Must be lower-case kebab-case.")

    # 3. Meta description check
    meta_match = re.search(r"^(?:description|meta_description):\s*([^\n\r]+)", content, re.MULTILINE)
    if meta_match:
        meta_desc = meta_match.group(1).strip().strip("'\"")
        if len(meta_desc) < 50 or len(meta_desc) > 160:
            issues.append(
                f"Meta description length ({len(meta_desc)} chars) outside optimal SEO range (50-160 chars)."
            )
    else:
        # Check first paragraph length
        paragraphs = [p.strip() for p in content.split("\n\n") if p.strip() and not p.startswith("#")]
        if not paragraphs or len(paragraphs[0]) < 50:
            issues.append("Missing explicit meta description and lead paragraph is too short (< 50 chars).")

    # 4. Self-contained SVG/HTML check (no external resource loading)
    external_refs = re.findall(
        r"""(?:src|href|url)\s*=\s*['"](https?://[^\s'"]+)['"]|url\((https?://[^\s)]+)\)""",
        content,
        re.IGNORECASE,
    )
    external_urls = [u[0] or u[1] for u in external_refs if u[0] or u[1]]
    if external_urls:
        issues.append(
            f"Found external asset/script/style URLs (assets must be self-contained): {external_urls[:3]}"
        )

    # 5. Optional checks/check_posts.py run
    check_script = Path("checks/check_posts.py")
    if not check_script.exists():
        alt_script = file_path.parent.parent / "checks" / "check_posts.py"
        if alt_script.exists():
            check_script = alt_script
    script_passed = True
    if check_script.exists():
        try:
            res = subprocess.run(
                ["python3", str(check_script), str(file_path)],
                env=_build_scrubbed_gate_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                script_passed = False
                raw_out = res.stderr.strip() or res.stdout.strip()
                issues.append(
                    f"checks/check_posts.py failed: {_gate_checks.redact_secrets_in_text(raw_out)}"
                )
        except Exception as exc:
            script_passed = False
            issues.append(f"Error running checks/check_posts.py: {exc}")

    seo_passed = has_h1 and has_h2 and (not any("slug" in i or "Meta description" in i for i in issues))
    self_contained = len(external_urls) == 0
    passed = len(issues) == 0

    return {
        "status": "passed" if passed else "failed",
        "seo_passed": seo_passed,
        "self_contained_passed": self_contained,
        "external_check_passed": script_passed,
        "slug": slug,
        "issues": issues,
    }


def validate_handoff_manifest(manifest_json: str, role: str | None = None, expected_task_id: str | None = None) -> dict[str, Any]:
    """Validate that an inter-agent handoff manifest JSON strictly contains all 9 required fields.

    Required fields:
    - task_id: Identifier of the task
    - status: Execution status (e.g., 'completed', 'blocked')
    - summary: High-level summary of work accomplished
    - files_changed: List of files created or modified
    - tests: Details of executed tests or test results
    - evidence: Proof of verification (logs, diffs, metrics)
    - risks: Identified risks or edge cases
    - requires_decision: Boolean flag indicating if human input is needed
    - next_action: Concrete recommended follow-up step

    :param manifest_json: JSON string or markdown block containing the manifest.
    :returns: Validation outcome, missing fields (if any), and parsed manifest dictionary.
    """
    raw_str = manifest_json.strip()
    if raw_str.startswith("```"):
        raw_str = re.sub(r"^```(?:json)?\s*", "", raw_str, flags=re.MULTILINE)
        raw_str = re.sub(r"\s*```$", "", raw_str, flags=re.MULTILINE).strip()

    try:
        data = json.loads(raw_str)
    except Exception as exc:
        return {
            "valid": False,
            "status": "invalid_json",
            "error": f"JSON decode error: {exc}",
            "missing_fields": [],
            "manifest": None,
        }

    if not isinstance(data, dict):
        return {
            "valid": False,
            "status": "invalid_format",
            "error": f"Expected JSON object, got {type(data).__name__}",
            "missing_fields": [],
            "manifest": None,
        }

    required_fields = [
        "task_id",
        "status",
        "summary",
        "files_changed",
        "tests",
        "evidence",
        "risks",
        "requires_decision",
        "next_action",
    ]

    missing = [f for f in required_fields if f not in data]
    type_errors = _acceptance.problems(data, role, expected_task_id)
    is_valid = len(missing) == 0 and len(type_errors) == 0

    return {
        "valid": is_valid,
        "status": "valid" if is_valid else "rejected",
        "missing_fields": missing,
        "type_errors": type_errors,
        "manifest": data if is_valid else None,
    }


# ── Postiz Self-Hosted API Integration ─────────────────────────────────────────

STORY_SUPPORTED_PROVIDERS = frozenset({"instagram", "instagram-standalone", "facebook"})
INSTAGRAM_PROVIDERS = frozenset({"instagram", "instagram-standalone"})
THREAD_SUPPORTED_PROVIDERS = frozenset({"threads"})
VALID_CHANNEL_POST_TYPES = frozenset({"post", "story"})
_EXPLICIT_MEDIA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}


def _sanitize_error_text(text: str, api_key: str | None = None) -> str:
    """Redact configured API key if echoed in error text."""
    if api_key and api_key != "postiz-api-key-placeholder" and api_key in text:
        return text.replace(api_key, "***")
    return text


def _validate_timeout_sec(timeout_sec: Any) -> float:
    """Validate timeout_sec is a finite positive number (reject bool, <=0, NaN, Inf)."""
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError(f"timeout_sec phải là số dương hữu hạn, nhận {timeout_sec!r}.")
    try:
        val = float(timeout_sec)
    except OverflowError as exc:
        raise ValueError("timeout_sec phải là số dương hữu hạn.") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"timeout_sec phải > 0 và hữu hạn, nhận {timeout_sec!r}.")
    return val


def _guess_media_mime(path_obj: Path) -> str:
    """Resolve media MIME type with explicit video/image overrides."""
    import mimetypes

    override = _EXPLICIT_MEDIA_MIME_TYPES.get(path_obj.suffix.lower())
    if override:
        return override
    mime_type, _ = mimetypes.guess_type(str(path_obj))
    return mime_type or "application/octet-stream"


def _sanitize_multipart_filename(name: str) -> str:
    """Sanitize basename for Content-Disposition header (strip CR/LF/NUL, escape backslash and quote)."""
    base = Path(name).name if name else ""
    clean = re.sub(r"[\r\n\x00]", "", base)
    if not clean:
        clean = "upload"
    return clean.replace("\\", "\\\\").replace('"', '\\"')


class _MultipartFileStream:
    """Context-managed streaming multipart/form-data body with exact Content-Length."""

    CHUNK_SIZE = 65536

    def __init__(self, path_obj: Path, boundary: str, mime_type: str) -> None:
        self._fp = path_obj.open("rb")
        try:
            st = os.fstat(self._fp.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Asset path is not a regular file: {path_obj}")
            if st.st_size == 0:
                raise ValueError(f"Asset file is empty (0 bytes): {path_obj}")
            safe_name = _sanitize_multipart_filename(path_obj.name)
            self._prefix = (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode("utf-8")
            self._suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
            self._file_size = st.st_size
            self.content_length = len(self._prefix) + self._file_size + len(self._suffix)
            self._prefix_pos = 0
            self._suffix_pos = 0
            self._file_done = False
            self._bytes_read = 0
        except BaseException:
            self.close()
            raise

    def snapshot(self):
        """Bind uploads to a private stream whose lifetime follows this context."""
        digest = hashlib.sha256()
        with tempfile.TemporaryFile() as temp:
            remaining = self._file_size
            while remaining:
                chunk = self._fp.read(min(remaining, self.CHUNK_SIZE))
                if not chunk:
                    raise OSError("Asset shortened before approval")
                temp.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if self._fp.read(1):
                raise OSError("Asset grew before approval")
            temp.seek(0)
            self._fp.close()
            self._fp = os.fdopen(os.dup(temp.fileno()), "rb")
        return digest.hexdigest()

    def __enter__(self) -> _MultipartFileStream:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._fp is not None:
            try:
                self._fp.close()
            finally:
                self._fp = None

    def read(self, size: int = -1) -> bytes:
        if self._fp is None:
            raise ValueError("I/O operation on closed multipart stream.")
        if size == 0:
            return b""
        max_bytes = self.CHUNK_SIZE if size is None or size < 0 else min(size, self.CHUNK_SIZE)

        if self._prefix_pos < len(self._prefix):
            end = min(len(self._prefix), self._prefix_pos + max_bytes)
            chunk = self._prefix[self._prefix_pos:end]
            self._prefix_pos = end
            return chunk

        if not self._file_done:
            chunk = self._fp.read(max_bytes)
            if chunk:
                self._bytes_read += len(chunk)
                if self._bytes_read > self._file_size:
                    raise OSError(
                        f"File size changed while streaming (expected {self._file_size} bytes, read {self._bytes_read} bytes)."
                    )
                return chunk
            if self._bytes_read != self._file_size:
                raise OSError(
                    f"File truncated while streaming (expected {self._file_size} bytes, read {self._bytes_read} bytes)."
                )
            self._file_done = True

        if self._suffix_pos < len(self._suffix):
            end = min(len(self._suffix), self._suffix_pos + max_bytes)
            chunk = self._suffix[self._suffix_pos:end]
            self._suffix_pos = end
            return chunk

        return b""

    def __iter__(self):
        while True:
            chunk = self.read(self.CHUNK_SIZE)
            if not chunk:
                break
            yield chunk


def _get_postiz_config() -> tuple[str, str]:
    """Resolve normalized Postiz API Base URL and API key from env or postiz.env."""
    if is_worker_env():
        raise PermissionError("Permission denied for worker (CREW_WORKER=1): postiz config")
    raw_url = os.environ.get("POSTIZ_API_URL", "").strip()
    api_key = os.environ.get("POSTIZ_API_KEY", "").strip()
    if not raw_url or not api_key:
        # Fallback: file key chmod 600, không commit (mặc định ~/.claude/company/postiz.env)
        env_file = Path(os.environ.get("POSTIZ_ENV_FILE", "~/.claude/company/postiz.env")).expanduser()
        file_config: dict[str, str] = {}
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                k, _, v = line.strip().partition("=")
                if k in ("POSTIZ_API_URL", "POSTIZ_API_KEY"):
                    file_config[k] = v.strip().strip("\"'").strip()
        raw_url = raw_url or file_config.get("POSTIZ_API_URL", "")
        api_key = api_key or file_config.get("POSTIZ_API_KEY", "")
    raw_url = raw_url.rstrip("/")
    if not raw_url:
        raise RuntimeError("POSTIZ_API_URL chưa cấu hình (env hoặc ~/.claude/company/postiz.env).")
    if not (raw_url.endswith("/public/v1") or raw_url.endswith("/api/public/v1")):
        if "/api" in raw_url:
            raw_url = f"{raw_url}/public/v1"
        else:
            raw_url = f"{raw_url}/api/public/v1"
    return raw_url, api_key


def _current_postiz_api_key() -> str:
    """Best-effort lookup of configured Postiz API key for error sanitization without raising."""
    if is_worker_env():
        return ""
    try:
        _, key = _get_postiz_config()
        return key
    except Exception:
        return os.environ.get("POSTIZ_API_KEY", "").strip()


_DEFAULT_URLOPEN = urllib.request.urlopen


class _PostizRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects outside the authenticated origin, including TLS downgrade."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        def origin(url):
            parsed = urllib.parse.urlsplit(url)
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
            return parsed.scheme.lower(), parsed.hostname, port

        target = urllib.parse.urljoin(req.full_url, newurl)
        try:
            same_origin = origin(req.full_url) == origin(target)
        except ValueError:
            same_origin = False
        if not same_origin:
            # Remove both header stores before rejecting, so error handling cannot reuse credentials.
            for store in (req.headers, req.unredirected_hdrs):
                for name in list(store):
                    if name.lower() in ("authorization", "x-api-key"):
                        del store[name]
            raise urllib.error.HTTPError(req.full_url, code, "Unsafe Postiz redirect blocked", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _postiz_urlopen(req, timeout):
    """Keep existing urlopen test doubles while securing the real urllib transport."""
    if urllib.request.urlopen is not _DEFAULT_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    return urllib.request.build_opener(_PostizRedirectHandler()).open(req, timeout=timeout)


def _postiz_authorize(gate, action, base_url, api_key, target, payload):
    """Bind the exact outbound body to the destination, credential and operation."""
    data = {
        "action": action, "channel": "postiz",
        "account": hashlib.sha256((base_url + "\0" + api_key).encode()).hexdigest(),
        "target": target, "version": "v1",
        "content": json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False),
    }
    if gate:
        try:
            if isinstance(gate, str) and _approvals.consume(_run_ledger.RunLedger(), gate, data):
                return None
        except (OSError, ValueError, sqlite3.Error):
            pass
        return {"status": "blocked", "error": "Approval invalid, expired, consumed or unavailable. Check delivery before retrying."}
    return {"status": "approval_required", "approval_payload": data, "endpoint": base_url,
            "message": "Review this payload locally with crew approval. Repeat with approval_gate only after owner approval."}


def _postiz_request(method: str, path: str, payload: Any = None, *, config=None) -> Any:
    """Gọi Postiz Public API; raise RuntimeError kèm body lỗi."""
    import urllib.error
    import urllib.request

    base_url, api_key = config or _get_postiz_config()
    if not api_key or api_key == "postiz-api-key-placeholder":
        raise RuntimeError("POSTIZ_API_KEY chưa cấu hình (env hoặc ~/.claude/company/postiz.env).")
    headers = {"Authorization": api_key, "User-Agent": "Omnigent-Postiz-Integration/1.0", "Content-Type": "application/json"}
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(f"{base_url}{path}", data=body, headers=headers, method=method)
    try:
        with _postiz_urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        err_body = _sanitize_error_text(e.read().decode("utf-8", "replace"), api_key)
        raise RuntimeError(f"Postiz API {e.code}: {err_body}") from e
    except Exception as exc:
        raise RuntimeError(_sanitize_error_text(str(exc), api_key)) from exc


def _media_cache_file() -> Path:
    """File id → path ảnh do upload_postiz_asset ghi (mặc định ~/.claude/company/postiz_media.json)."""
    return Path(os.environ.get("POSTIZ_MEDIA_CACHE", "~/.claude/company/postiz_media.json")).expanduser()


def _read_media_cache(cache_file: Path) -> dict[str, str]:
    """Read and validate the flat {id: path} media cache JSON file."""
    if not cache_file.exists():
        return {}
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Postiz media cache bị hỏng JSON tại {cache_file}: {exc}") from exc
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        raise ValueError(f"Postiz media cache tại {cache_file} phải là JSON object string->string.")
    return dict(raw)


def _write_media_cache_atomic(cache_file: Path, cache: dict[str, str]) -> None:
    """Atomically write media cache via temp file in same directory + os.replace."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cache_file.parent),
            prefix=f".{cache_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_fp:
            tmp_path = tmp_fp.name
            tmp_fp.write(json.dumps(cache, indent=1))
            tmp_fp.flush()
            os.fsync(tmp_fp.fileno())
        os.replace(tmp_path, cache_file)
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _pick_non_empty_str(data: dict[str, Any], *keys: str) -> str | None:
    """Return the first non-empty scalar string value among keys, never coercing None/bool."""
    for key in keys:
        val = data.get(key)
        if val is None or isinstance(val, (bool, dict, list)):
            continue
        text = str(val).strip()
        if text:
            return text
    return None


def _media_objs(media: list[str | dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Chuẩn hoá media thành {id, path, ...}: hỗ trợ cache lookup và thumbnailTimestamp.

    Media ID trần (hoặc dict thiếu/None path) được tra path trong cache upload; thiếu path hoặc sai schema thì raise.
    """
    if media is None:
        return []
    if not isinstance(media, list):
        raise ValueError("media_ids phải là danh sách (list) hoặc None.")
    if not media:
        return []

    cache: dict[str, str] | None = None

    def _get_cache() -> dict[str, str]:
        nonlocal cache
        if cache is None:
            try:
                cache = _read_media_cache(_media_cache_file())
            except OSError as exc:
                api_key = _get_postiz_config()[1]
                raise ValueError(_sanitize_error_text(f"Cannot read Postiz media cache: {exc}", api_key)) from exc
        return cache

    objs: list[dict[str, Any]] = []
    for idx, item in enumerate(media):
        if isinstance(item, str):
            media_id = item.strip()
            if not media_id:
                raise ValueError(f"media_ids[{idx}] không được rỗng.")
            cached_path = _get_cache().get(media_id, "").strip()
            if not cached_path:
                raise ValueError(
                    f"Ảnh {media_id!r} thiếu path: truyền {{'id': ..., 'path': ...}} "
                    "hoặc upload lại bằng upload_postiz_asset để lưu path."
                )
            objs.append({"id": media_id, "path": cached_path})
        elif isinstance(item, dict):
            obj = dict(item)
            raw_id = obj.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"media_ids[{idx}]['id'] phải là chuỗi không rỗng.")
            media_id = raw_id.strip()
            obj["id"] = media_id

            if "path" not in obj or obj["path"] is None:
                cached_path = _get_cache().get(media_id, "").strip()
                if not cached_path:
                    raise ValueError(
                        f"Ảnh {media_id!r} thiếu path: truyền {{'id': ..., 'path': ...}} "
                        "hoặc upload lại bằng upload_postiz_asset để lưu path."
                    )
                obj["path"] = cached_path
            else:
                raw_path = obj["path"]
                if not isinstance(raw_path, str) or not raw_path.strip():
                    raise ValueError(f"media_ids[{idx}]['path'] phải là chuỗi không rỗng.")
                obj["path"] = raw_path.strip()

            if "thumbnailTimestamp" in obj:
                ts = obj["thumbnailTimestamp"]
                if ts is None:
                    del obj["thumbnailTimestamp"]
                else:
                    try:
                        valid_ts = not isinstance(ts, bool) and isinstance(ts, (int, float)) and math.isfinite(float(ts)) and ts >= 0
                    except OverflowError:
                        valid_ts = False
                    if not valid_ts:
                        raise ValueError(
                            f"media_ids[{idx}]['thumbnailTimestamp'] phải là số hữu hạn >= 0 (nhận {ts!r})."
                        )
            objs.append(obj)
        else:
            raise ValueError(f"media_ids[{idx}] phải là str hoặc dict, nhận {type(item).__name__}.")
    return objs


def _normalize_channel_post_type(channel_post_type: Any, allow_none: bool = False) -> str | None:
    """Validate and normalize channel_post_type ('post' or 'story')."""
    if channel_post_type is None:
        if allow_none:
            return None
        raise ValueError("Invalid channel_post_type 'None'. Must be either 'post' or 'story'.")
    if not isinstance(channel_post_type, str):
        raise ValueError(
            f"Invalid channel_post_type {channel_post_type!r}. Must be either 'post' or 'story'."
        )
    clean = channel_post_type.strip().lower()
    if clean not in VALID_CHANNEL_POST_TYPES:
        raise ValueError(
            f"Invalid channel_post_type '{channel_post_type}'. Must be either 'post' or 'story'."
        )
    return clean


def _build_postiz_settings(
    provider: str | None,
    channel_post_type: str | None,
    existing_settings: Any = None,
) -> tuple[dict[str, Any], str]:
    """Merge and validate Postiz channel settings and effective channel_post_type."""
    if existing_settings is None:
        settings: dict[str, Any] = {}
    elif isinstance(existing_settings, str):
        try:
            parsed = json.loads(existing_settings)
        except json.JSONDecodeError as exc:
            raise ValueError(f"settings JSON không hợp lệ: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("settings phải là JSON object (dict).")
        settings = dict(parsed)
    elif isinstance(existing_settings, dict):
        settings = dict(existing_settings)
    else:
        raise ValueError(f"settings phải là dict, JSON string hoặc None, nhận {type(existing_settings).__name__}.")

    provider_raw = provider.strip() if isinstance(provider, str) and provider.strip() else None
    provider_key = provider_raw.lower() if provider_raw else None

    if "__type" in settings and settings["__type"] is not None:
        existing_type = settings["__type"]
        if not isinstance(existing_type, str) or not existing_type.strip():
            raise ValueError(f"settings.__type không hợp lệ: {existing_type!r}.")
        if provider_key and existing_type.strip().lower() != provider_key:
            raise ValueError(
                f"settings.__type ({existing_type!r}) mâu thuẫn với provider của kênh ({provider_raw!r})."
            )
    settings["__type"] = provider_raw or "unknown"

    if channel_post_type is not None:
        effective = channel_post_type
        if effective == "story":
            if provider_key not in STORY_SUPPORTED_PROVIDERS:
                raise ValueError(
                    f"channel_post_type='story' không hỗ trợ cho kênh {provider_raw or 'unknown'!r}. "
                    f"Chỉ hỗ trợ: {', '.join(sorted(STORY_SUPPORTED_PROVIDERS))}."
                )
            settings["post_type"] = "story"
        else:
            if provider_key in INSTAGRAM_PROVIDERS:
                settings["post_type"] = "post"
            elif provider_key == "facebook" and "post_type" in settings:
                settings["post_type"] = "post"
    else:
        existing_post_type = settings.get("post_type")
        if existing_post_type is not None:
            if not isinstance(existing_post_type, str) or not existing_post_type.strip():
                raise ValueError(f"settings.post_type không hợp lệ: {existing_post_type!r}.")
            effective_raw = existing_post_type.strip().lower()
            if effective_raw in VALID_CHANNEL_POST_TYPES:
                effective = effective_raw
                settings["post_type"] = effective
            else:
                effective = effective_raw
        else:
            effective = "post"
            if provider_key in INSTAGRAM_PROVIDERS:
                settings["post_type"] = "post"

        if effective == "story" and provider_key not in STORY_SUPPORTED_PROVIDERS:
            raise ValueError(
                f"channel_post_type='story' không hỗ trợ cho kênh {provider_raw or 'unknown'!r}. "
                f"Chỉ hỗ trợ: {', '.join(sorted(STORY_SUPPORTED_PROVIDERS))}."
            )

    if provider_key in INSTAGRAM_PROVIDERS:
        settings.setdefault("collaborators", [])

    return settings, effective


def _build_thread_values(
    provider: str | None,
    channel_post_type: str,
    head_value: dict[str, Any],
    thread_items: list[dict[str, Any]] | None,
    *,
    mode: str,
    existing_posts: list[dict[str, Any]] | None = None,
    head_post: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build Postiz posts[0].value array with strict validation and edit sibling protection."""
    if thread_items is not None and not isinstance(thread_items, list):
        raise ValueError("thread_items phải là danh sách (list) hoặc None.")
    items = thread_items or []

    provider_key = provider.strip().lower() if isinstance(provider, str) and provider.strip() else None

    siblings: list[dict[str, Any]] = []
    sibling_ids_ordered: list[str] = []
    posts_by_id: dict[str, dict[str, Any]] = {}
    head_id: str | None = None
    head_group: Any = None
    head_integration_id: Any = None

    if mode == "edit":
        assert head_post is not None
        head_id = head_post.get("id")
        head_group = head_post.get("group")
        head_integration_id = (head_post.get("integration") or {}).get("id")
        for p in existing_posts or []:
            pid = p.get("id")
            if pid:
                posts_by_id[pid] = p
            if (
                pid != head_id
                and head_group is not None
                and p.get("group") == head_group
                and (p.get("integration") or {}).get("id") == head_integration_id
            ):
                siblings.append(p)
                if pid:
                    sibling_ids_ordered.append(pid)

        if siblings and not items:
            raise ValueError(
                f"Bài viết thuộc chuỗi có {len(sibling_ids_ordered)} bài nối tiếp "
                f"({', '.join(sibling_ids_ordered)}); bắt buộc truyền đầy đủ trong thread_items để tránh cắt chuỗi."
            )

    if not items:
        return [head_value]

    if provider_key not in THREAD_SUPPORTED_PROVIDERS:
        raise ValueError(
            f"thread_items chỉ hỗ trợ cho kênh threads (kênh hiện tại: {provider or 'unknown'!r})."
        )
    if channel_post_type == "story":
        raise ValueError("Không thể kết hợp thread_items với channel_post_type='story'.")

    allowed_keys = {"content", "media_ids"} if mode == "publish" else {"content", "media_ids", "id"}
    seen_reply_ids: set[str] = set()
    reply_values: list[dict[str, Any]] = []

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"thread_items[{idx}] phải là dict, nhận {type(item).__name__}.")
        extra_keys = sorted(set(item.keys()) - allowed_keys)
        if extra_keys:
            raise ValueError(
                f"thread_items[{idx}] chứa khoá không hợp lệ: {', '.join(extra_keys)}."
            )

        raw_content = item.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            raise ValueError(f"thread_items[{idx}]['content'] bắt buộc là chuỗi không rỗng.")
        clean_item_content = raw_content.strip()

        if mode == "edit" and "id" in item:
            raw_reply_id = item["id"]
            if not isinstance(raw_reply_id, str) or not raw_reply_id.strip():
                raise ValueError(f"thread_items[{idx}]['id'] phải là chuỗi không rỗng.")
            reply_id = raw_reply_id.strip()
            if reply_id == head_id:
                raise ValueError(f"thread_items[{idx}]['id'] không được trùng post_id gốc ({head_id!r}).")
            if reply_id in seen_reply_ids:
                raise ValueError(f"thread_items[{idx}]['id'] bị trùng lặp ({reply_id!r}).")
            seen_reply_ids.add(reply_id)

            target = posts_by_id.get(reply_id)
            if not target:
                raise ValueError(
                    f"thread_items[{idx}]['id'] ({reply_id!r}) không tồn tại trong danh sách bài viết Postiz."
                )
            if head_group is None or target.get("group") != head_group:
                raise ValueError(
                    f"thread_items[{idx}]['id'] ({reply_id!r}) không thuộc cùng group với bài gốc."
                )
            if (target.get("integration") or {}).get("id") != head_integration_id:
                raise ValueError(
                    f"thread_items[{idx}]['id'] ({reply_id!r}) không thuộc cùng integration với bài gốc."
                )
            if target.get("state") not in ("QUEUE", "DRAFT"):
                raise ValueError(
                    f"thread_items[{idx}]['id'] ({reply_id!r}) đang ở trạng thái {target.get('state')!r}, chỉ sửa được QUEUE/DRAFT."
                )
            if "media_ids" not in item or item["media_ids"] is None:
                raise ValueError(
                    f"thread_items[{idx}] có 'id' ({reply_id!r}) bắt buộc truyền tường minh 'media_ids' (list, [] nếu không có media)."
                )
            if not isinstance(item["media_ids"], list):
                raise ValueError(f"thread_items[{idx}]['media_ids'] phải là list.")
            try:
                item_media = _media_objs(item["media_ids"])
            except ValueError as exc:
                raise ValueError(f"thread_items[{idx}]: {exc}") from exc
            reply_values.append({"id": reply_id, "content": clean_item_content, "image": item_media})
        else:
            try:
                item_media = _media_objs(item.get("media_ids"))
            except ValueError as exc:
                raise ValueError(f"thread_items[{idx}]: {exc}") from exc
            reply_values.append({"content": clean_item_content, "image": item_media})

    if mode == "edit" and siblings:
        missing = [sid for sid in sibling_ids_ordered if sid not in seen_reply_ids]
        if missing:
            raise ValueError(
                f"thread_items thiếu các reply ID hiện có trong cùng group: {', '.join(missing)}."
            )

    return [head_value, *reply_values]


def _normalize_iso_datetime(dt_str: str) -> tuple[str, str]:
    """Parse a datetime string and return (iso_vietnam_tz, iso_utc)."""
    clean_str = dt_str.strip()
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    vn_tz = ZoneInfo("Asia/Ho_Chi_Minh")
    try:
        if clean_str.endswith("Z"):
            clean_str = clean_str[:-1] + "+00:00"
        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=vn_tz)
        dt_vn = dt.astimezone(vn_tz)
        dt_utc = dt.astimezone(timezone.utc)
        return dt_vn.isoformat(), dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except Exception:
        return clean_str, clean_str


def get_postiz_channels() -> dict[str, Any]:
    """Fetch connected social media channels from the self-hosted Postiz instance.

    Calls GET {POSTIZ_API_URL}/integrations with the Authorization header.
    Returns channel identifiers, names, and provider types to map posts accurately without hallucination.

    :returns: Dictionary with channels list, total count, and connection status.
    """
    if (denied := _deny_if_worker("get_postiz_channels")) is not None:
        return denied
    base_url, api_key = _get_postiz_config()
    endpoint = f"{base_url}/integrations"

    if not api_key or api_key == "postiz-api-key-placeholder":
        return {
            "status": "warning",
            "message": "POSTIZ_API_KEY is not configured or using default placeholder.",
            "channels": [],
            "total": 0,
            "endpoint": endpoint,
        }

    headers = {
        "Authorization": api_key,
        "x-api-key": api_key,
        "User-Agent": "Omnigent-Postiz-Integration/1.0",
        "Accept": "application/json",
    }

    try:
        data = None
        status_code = 500
        resp_text = ""
        try:
            import httpx

            with httpx.Client(timeout=15.0, follow_redirects=False) as client:
                resp = client.get(endpoint, headers=headers)
                status_code = resp.status_code
                resp_text = resp.text
                if status_code == 200:
                    data = resp.json()
        except ImportError:
            import urllib.request

            req = urllib.request.Request(endpoint, headers=headers)
            with _postiz_urlopen(req, timeout=15.0) as uresp:
                status_code = uresp.status
                resp_text = uresp.read().decode("utf-8")
                if status_code == 200:
                    data = json.loads(resp_text)

        if status_code == 200 and data is not None:
            channels_raw = data if isinstance(data, list) else data.get("integrations", data.get("data", []))
            channels = []
            for ch in channels_raw:
                if isinstance(ch, dict):
                    channels.append({
                        "id": ch.get("id"),
                        "name": ch.get("name") or ch.get("username") or ch.get("identifier"),
                        "providerIdentifier": ch.get("providerIdentifier") or ch.get("identifier") or ch.get("provider") or ch.get("type"),
                        "disabled": ch.get("disabled", False),
                    })
            return {
                "status": "success",
                "total": len(channels),
                "channels": channels,
            }
        else:
            return {
                "status": "error",
                "status_code": status_code,
                "error": _sanitize_error_text(f"Postiz API returned {status_code}: {resp_text}", api_key),
                "channels": [],
            }
    except Exception as exc:
        return {
            "status": "error",
            "error": _sanitize_error_text(f"Failed to connect to Postiz at {endpoint}: {exc}", api_key),
            "channels": [],
        }


def upload_postiz_asset(file_path: str, timeout_sec: float = 300.0, approval_gate: str | None = None) -> dict[str, Any]:
    """Upload an image, banner, or video asset to the self-hosted Postiz server.

    Validates timeout_sec and file existence at file_path, then performs a streaming
    multipart/form-data POST to {POSTIZ_API_URL}/upload with Authorization header.

    :param approval_gate: Single-use approved gate for the exact payload. Omit to preview before any write.
    :param file_path: Path to the media file (PNG, JPG, SVG, WebP, MP4, MOV, WebM, etc.).
    :param timeout_sec: Request timeout in seconds (default 300.0 for large video uploads).
    :returns: Dictionary with asset id, remote path/url, and upload status.
    """
    if (denied := _deny_if_worker("upload_postiz_asset")) is not None:
        return denied
    try:
        clean_timeout = _validate_timeout_sec(timeout_sec)
    except ValueError as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}

    path_obj = Path(file_path).resolve()
    if not path_obj.exists() or not path_obj.is_file():
        return {
            "status": "error",
            "error": f"Asset file not found at: {file_path}",
        }

    base_url, api_key = _get_postiz_config()
    endpoint = f"{base_url}/upload"

    if not api_key or api_key == "postiz-api-key-placeholder":
        return {
            "status": "warning",
            "message": "POSTIZ_API_KEY is not configured or using default placeholder.",
            "file_path": str(path_obj),
            "id": f"mock-{path_obj.stem}",
            "path": f"/uploads/{path_obj.name}",
        }

    mime_type = _guess_media_mime(path_obj)

    import urllib.error
    import urllib.request
    import uuid

    boundary = uuid.uuid4().hex
    try:
        with _MultipartFileStream(path_obj, boundary, mime_type) as body_stream:
            digest = body_stream.snapshot()
            denied = _postiz_authorize(approval_gate, "upload", base_url, api_key, path_obj.name,
                                       {"sha256": digest, "type": mime_type, "bytes": body_stream._file_size})
            if denied is not None:
                return denied
            headers = {
                "Authorization": api_key,
                "x-api-key": api_key,
                "User-Agent": "Omnigent-Postiz-Integration/1.0",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(body_stream.content_length),
            }
            req = urllib.request.Request(endpoint, data=body_stream, headers=headers, method="POST")
            with _postiz_urlopen(req, timeout=clean_timeout) as resp:
                res_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = _sanitize_error_text(e.read().decode("utf-8", "replace"), api_key)
        return {
            "status": "error",
            "status_code": e.code,
            "error": f"Postiz upload failed ({e.code}): {err_body}",
        }
    except ValueError as exc:
        return {
            "status": "error",
            "error": _sanitize_error_text(str(exc), api_key),
        }
    except Exception as exc:
        return {
            "status": "error",
            "error": f"Failed to upload asset to Postiz at {endpoint}: {_sanitize_error_text(str(exc), api_key)}",
        }

    if not isinstance(res_data, dict):
        return {
            "status": "error",
            "error": f"Postiz upload returned invalid JSON response type: {type(res_data).__name__}",
        }

    asset_id = _pick_non_empty_str(res_data, "id", "fileId", "path")
    asset_path = _pick_non_empty_str(res_data, "path", "url", "id")
    if not asset_id or not asset_path:
        return {
            "status": "error",
            "error": "Postiz upload response missing required 'id' or 'path' field.",
        }

    # Lưu path để publish/edit chỉ cần media ID vẫn gửi đủ {id, path}.
    cache_file = _media_cache_file()
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        # A separate, persistent inode keeps the lock valid across atomic cache replacement.
        with Path(f"{cache_file}.lock").open("a") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                cache = _read_media_cache(cache_file)
                cache[asset_id] = asset_path
                _write_media_cache_atomic(cache_file, cache)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except Exception as exc:
        return {
            "status": "error",
            "id": asset_id,
            "path": asset_path,
            "file_name": path_obj.name,
            "mime_type": mime_type,
            "error": _sanitize_error_text(f"Asset uploaded to Postiz ({asset_id}), but failed to update media cache at {cache_file}: {exc}", api_key),
        }

    return {
        "status": "success",
        "id": asset_id,
        "path": asset_path,
        "file_name": path_obj.name,
        "mime_type": mime_type,
    }


def publish_to_postiz(
    integration_id: str,
    content: str,
    scheduled_at_iso: str,
    media_ids: list[str | dict[str, Any]] | None = None,
    post_type: str = "draft",
    channel_post_type: str = "post",
    thread_items: list[dict[str, Any]] | None = None,
    record_gate: bool = False,
    approval_gate: str | None = None,
) -> dict[str, Any]:
    """Create or schedule a post on a connected Postiz integration channel.

    Supports standard posts, Video/Reels (with thumbnailTimestamp), Instagram/Facebook Stories,
    Carousels, and Threads chains via thread_items.

    :param approval_gate: Single-use approved gate for the exact payload. Omit to preview before any write.
    :param integration_id: Target social channel integration ID from get_postiz_channels.
    :param content: Post body text/copy (may be empty for Story with media).
    :param scheduled_at_iso: Desired publication time in ISO-8601 format.
    :param media_ids: Optional media from upload_postiz_asset: media ID or {"id", "path", ...}.
    :param post_type: Either 'draft' (default, safe for review) or 'schedule'.
    :param channel_post_type: Channel format: 'post' (default) or 'story' (Instagram/Facebook only).
    :param thread_items: Optional list of follow-up replies [{"content", "media_ids"}] for Threads.
    :param record_gate: When True and post_type='draft' succeeds, open a 'postiz_draft' Decision Gate (default: False).
    :returns: Result dictionary containing post_id, status, scheduled_at, and API response.
    """
    if (denied := _deny_if_worker("publish_to_postiz")) is not None:
        return denied
    try:
        image_objs = _media_objs(media_ids)
    except ValueError as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}

    if not isinstance(post_type, str):
        return {"status": "error", "error": f"Invalid post_type '{post_type}'. Must be either 'draft' or 'schedule'."}
    clean_type = post_type.lower().strip()
    if clean_type not in ("draft", "schedule"):
        return {
            "status": "error",
            "error": f"Invalid post_type '{post_type}'. Must be either 'draft' or 'schedule'.",
        }

    try:
        clean_channel_post_type = _normalize_channel_post_type(channel_post_type, allow_none=False)
    except ValueError as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}

    if not isinstance(integration_id, str) or not integration_id.strip():
        return {
            "status": "error",
            "error": "integration_id is required. Run get_postiz_channels() first to retrieve valid IDs.",
        }
    clean_integration_id = integration_id.strip()

    if not isinstance(content, str):
        return {"status": "error", "error": "content must be a string."}
    clean_content = content.strip()
    if clean_channel_post_type == "story":
        if len(image_objs) < 1:
            return {"status": "error", "error": "Story bắt buộc phải có ít nhất 1 media."}
    elif not clean_content:
        return {
            "status": "error",
            "error": "content cannot be empty.",
        }

    dt_vn, dt_utc = _normalize_iso_datetime(scheduled_at_iso)
    base_url, api_key = _get_postiz_config()
    endpoint = f"{base_url}/posts"
    is_placeholder = not api_key or api_key == "postiz-api-key-placeholder"

    provider: str | None = None
    if not is_placeholder:
        chans = get_postiz_channels().get("channels", [])
        provider = next((c["providerIdentifier"] for c in chans if c.get("id") == clean_integration_id), None)
        if not provider:
            return {"status": "error", "error": f"integration_id {integration_id} không có trong get_postiz_channels()."}

    try:
        settings, effective_channel_post_type = _build_postiz_settings(provider, clean_channel_post_type)
        head_value = {
            "content": "" if (effective_channel_post_type == "story" and not clean_content) else clean_content,
            "image": image_objs,
        }
        values = _build_thread_values(
            provider,
            effective_channel_post_type,
            head_value,
            thread_items,
            mode="publish",
        )
    except ValueError as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}

    payload = {
        "type": clean_type,
        "date": dt_utc,
        "shortLink": False,
        "tags": [],
        "posts": [
            {
                "integration": {"id": clean_integration_id},
                "value": values,
                "settings": settings,
            }
        ],
    }

    if is_placeholder:
        return {
            "status": "warning",
            "message": "POSTIZ_API_KEY is not configured or using default placeholder.",
            "dry_run": True,
            "post_type": clean_type,
            "integration_id": integration_id,
            "scheduled_at_vn": dt_vn,
            "scheduled_at_utc": dt_utc,
            "payload_preview": payload,
        }

    denied = _postiz_authorize(approval_gate, "create", base_url, api_key, clean_integration_id, payload)
    if denied is not None:
        return denied
    headers = {
        "Authorization": api_key,
        "x-api-key": api_key,
        "Content-Type": "application/json",
        "User-Agent": "Omnigent-Postiz-Integration/1.0",
    }

    try:
        data = None
        status_code = 500
        resp_text = ""
        try:
            import httpx
        except ImportError:
            httpx = None
        if httpx is not None:
            with httpx.Client(timeout=30.0, follow_redirects=False) as client:
                resp = client.post(endpoint, headers=headers, json=payload)
                status_code = resp.status_code
                resp_text = resp.text
                if status_code in (200, 201):
                    data = resp.json()
        else:
            import urllib.request

            req_bytes = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(endpoint, data=req_bytes, headers=headers, method="POST")
            with _postiz_urlopen(req, timeout=30.0) as uresp:
                status_code = uresp.status
                resp_text = uresp.read().decode("utf-8")
                if status_code in (200, 201):
                    data = json.loads(resp_text)

        if status_code in (200, 201) and data is not None:
            first = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
            post_id = first.get("postId") or first.get("id")
            result: dict[str, Any] = {
                "status": "success",
                "post_id": post_id,
                "post_type": clean_type,
                "integration_id": integration_id,
                "scheduled_at_vn": dt_vn,
                "response": data,
            }
            if record_gate and clean_type == "draft":
                try:
                    gate_title = _run_ledger.sanitize_error_excerpt(
                        f"Duyệt nháp Postiz ({clean_channel_post_type}) trên {clean_integration_id}",
                        max_len=160,
                    )
                    gate_question = _run_ledger.sanitize_error_excerpt(
                        f"Duyệt bản nháp Postiz post_id={post_id or 'unknown'} "
                        f"(dự kiến {dt_vn}) trước khi lên lịch đăng?",
                        max_len=360,
                    )
                    gate = _run_ledger.create_decision_gate(
                        source="postiz_draft",
                        title=gate_title or "Duyệt nháp Postiz",
                        question=gate_question or "Duyệt bản nháp Postiz trước khi đăng?",
                        repo_or_channel=clean_integration_id,
                        options=["approved", "rejected"],
                        artifact_ref=str(post_id) if post_id else None,
                    )
                    result["gate_id"] = gate.get("gate_id")
                except Exception as gate_exc:
                    result["gate_warning"] = _sanitize_error_text(str(gate_exc), api_key)
            return result
        else:
            return {
                "status": "error",
                "status_code": status_code,
                "error": f"Postiz post creation failed ({status_code}): {_sanitize_error_text(resp_text, api_key)}",
                "payload": payload,
            }
    except Exception as exc:
        return {
            "status": "error",
            "error": f"Failed to post to Postiz at {endpoint}: {_sanitize_error_text(str(exc), api_key)}",
        }


def list_postiz_posts(start_iso: str | None = None, end_iso: str | None = None) -> dict[str, Any]:
    """Liệt kê bài trên Postiz (mặc định 7 ngày trước tới 60 ngày sau).

    :param start_iso: Mốc bắt đầu ISO-8601 (tuỳ chọn).
    :param end_iso: Mốc kết thúc ISO-8601 (tuỳ chọn).
    :returns: Danh sách bài gồm id, state (QUEUE/DRAFT/PUBLISHED/ERROR), publishDate (UTC), kênh và nội dung.
    """
    if (denied := _deny_if_worker("list_postiz_posts")) is not None:
        return denied
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    start = _normalize_iso_datetime(start_iso)[1] if start_iso else (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end = _normalize_iso_datetime(end_iso)[1] if end_iso else (now + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        data = _postiz_request("GET", f"/posts?startDate={start}&endDate={end}")
    except Exception as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}
    posts = data if isinstance(data, list) else data.get("posts", [])
    return {
        "status": "success",
        "total": len(posts),
        "posts": [
            {
                "id": p.get("id"),
                "state": p.get("state"),
                "publishDate": p.get("publishDate"),
                "integration_id": (p.get("integration") or {}).get("id"),
                "provider": (p.get("integration") or {}).get("providerIdentifier"),
                "content": p.get("content"),
            }
            for p in posts
        ],
    }


def edit_postiz_post(
    post_id: str,
    media_ids: list[str | dict[str, Any]],
    content: str | None = None,
    scheduled_at_iso: str | None = None,
    channel_post_type: str | None = None,
    thread_items: list[dict[str, Any]] | None = None,
    approval_gate: str | None = None,
) -> dict[str, Any]:
    """Sửa bài QUEUE/DRAFT trên Postiz: nội dung, media, giờ đăng, định dạng và chuỗi Threads.

    Public API không có PUT/PATCH; POST /posts với value[].id = post_id sẽ ghi đè tại chỗ.
    API không trả media hiện tại nên media_ids BẮT BUỘC: truyền đủ media mong muốn sau khi sửa, [] để bỏ media.

    :param approval_gate: Single-use approved gate for the exact payload. Omit to preview before any write.
    :param post_id: ID bài lấy từ list_postiz_posts.
    :param media_ids: Media của bài sau khi sửa (bắt buộc, [] = không media): media ID hoặc {"id", "path", ...}.
    :param content: Nội dung mới (None = giữ nguyên; "" cho phép xoá caption trên Story có media).
    :param scheduled_at_iso: Giờ đăng mới ISO-8601, không có múi giờ thì hiểu là +07:00 (None = giữ nguyên).
    :param channel_post_type: Tuỳ chọn đổi định dạng kênh ('post' hoặc 'story'; None = giữ nguyên/mặc định).
    :param thread_items: Danh sách reply chuỗi Threads [{"id"?, "content", "media_ids"}] (bắt buộc đủ sibling ID nếu bài có chuỗi).
    :returns: Kết quả gồm post_id, state, publishDate sau khi sửa.
    """
    if (denied := _deny_if_worker("edit_postiz_post")) is not None:
        return denied
    if not isinstance(post_id, str) or not post_id.strip():
        return {"status": "error", "error": "post_id bắt buộc."}
    clean_post_id = post_id.strip()

    if media_ids is None:
        return {"status": "error", "error": "media_ids bắt buộc ([] nếu không có ảnh) vì API không trả ảnh hiện tại."}

    try:
        clean_channel_post_type = _normalize_channel_post_type(channel_post_type, allow_none=True)
        if content is not None and not isinstance(content, str):
            raise ValueError("content phải là chuỗi hoặc None.")
        if thread_items is not None and not isinstance(thread_items, list):
            raise ValueError("thread_items phải là danh sách (list) hoặc None.")
        head_image_objs = _media_objs(media_ids)
    except ValueError as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}

    try:
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        fmt = "%Y-%m-%dT%H:%M:%S.000Z"
        data = _postiz_request("GET", f"/posts?startDate={(now - timedelta(days=7)).strftime(fmt)}&endDate={(now + timedelta(days=120)).strftime(fmt)}")
        posts = data if isinstance(data, list) else data.get("posts", [])
        post = next((p for p in posts if p.get("id") == clean_post_id), None)
        if not post:
            return {"status": "error", "error": f"Không tìm thấy bài {clean_post_id} (-7 tới +120 ngày)."}
        if post.get("state") not in ("QUEUE", "DRAFT"):
            return {"status": "error", "error": f"Chỉ sửa được bài QUEUE/DRAFT; bài đang {post.get('state')}."}

        integration = post.get("integration") or {}
        integration_id = integration.get("id")
        provider = integration.get("providerIdentifier")
        if not integration_id or not provider:
            return {"status": "error", "error": f"Bài {clean_post_id} thiếu thông tin integration/providerIdentifier."}
        if "group" not in post or post.get("group") is None:
            return {"status": "error", "error": f"Bài {clean_post_id} thiếu trường group."}

        settings, effective_channel_post_type = _build_postiz_settings(
            provider,
            clean_channel_post_type,
            existing_settings=post.get("settings"),
        )

        if effective_channel_post_type == "story" and len(head_image_objs) < 1:
            return {"status": "error", "error": "Story bắt buộc phải có ít nhất 1 media."}

        existing_content = post.get("content")
        if content is None:
            head_content = "" if existing_content is None else existing_content
        elif effective_channel_post_type == "story" and not content.strip():
            head_content = ""
        else:
            head_content = content

        head_value = {
            "id": clean_post_id,
            "content": head_content,
            "image": head_image_objs,
        }
        values = _build_thread_values(
            provider,
            effective_channel_post_type,
            head_value,
            thread_items,
            mode="edit",
            existing_posts=posts,
            head_post=post,
        )

        payload = {
            "type": "draft" if post["state"] == "DRAFT" else "schedule",
            "date": _normalize_iso_datetime(scheduled_at_iso)[1] if scheduled_at_iso else post["publishDate"],
            "shortLink": False,
            "tags": [],
            "posts": [{
                "group": post["group"],
                "integration": {"id": integration_id},
                "value": values,
                "settings": settings,
            }],
        }
        config = _get_postiz_config()
        denied = _postiz_authorize(approval_gate, "edit", *config, clean_post_id, payload)
        if denied is not None:
            return denied
        res = _postiz_request("POST", "/posts", payload, config=config)
        return {"status": "success", "post_id": clean_post_id, "state": post["state"], "publishDate": payload["date"], "response": res}
    except Exception as exc:
        return {"status": "error", "error": _sanitize_error_text(str(exc), _current_postiz_api_key())}



def create_decision_gate(
    source: str,
    title: str,
    question: str,
    repo_or_channel: str = "",
    options: list[str] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    artifact_ref: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Create a pending Decision Gate in the SQLite Run Ledger (with mandatory PII/secret guard).

    :param source: Gate source ('code_diff', 'worker_failure', 'worker_decision', 'postiz_draft', 'zalo_campaign', 'setup_hook', 'other').
    :param title: Short human-readable title (no PII/secrets).
    :param question: Clear approval/decision question (no PII/secrets).
    :param repo_or_channel: Target repository path/slug or social channel identifier.
    :param options: Optional list of suggested decision options.
    :param run_id: Optional associated run_id in the Run Ledger.
    :param task_id: Optional associated task_id.
    :param artifact_ref: Optional non-sensitive artifact reference (post_id, queueId, spec/diff path).
    :param db_path: Optional override path for the SQLite ledger database.
    :returns: Created (or deduplicated) decision gate dict, or error dict if blocked by PII/secret guard.
    """
    if (denied := _deny_if_worker("create_decision_gate")) is not None:
        return denied
    try:
        return _run_ledger.create_decision_gate(
            source=source,
            title=title,
            question=question,
            repo_or_channel=repo_or_channel,
            options=options,
            run_id=run_id,
            task_id=task_id,
            artifact_ref=artifact_ref,
            db_path=db_path,
        )
    except (ValueError, KeyError, sqlite3.Error, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def resolve_decision_gate(
    gate_id: str,
    decision: str,
    resolution: str = "",
    resolved_by: str = "owner",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Resolve a pending Decision Gate (idempotent first-answer-wins).

    :param gate_id: Decision gate identifier.
    :param decision: Terminal decision ('approved', 'rejected', 'resolved', 'expired').
    :param resolution: Optional decision note (checked by PII/secret guard).
    :param resolved_by: Approver identifier (default: 'owner').
    :param db_path: Optional override path for the SQLite ledger database.
    :returns: Updated gate dict, conflict dict when already resolved differently, not_found dict, or error dict.
    """
    if os.environ.get("CREW_MORETECH") == "1":
        return {"status": "blocked", "error": "Owner approval required outside MORETECH."}
    if (denied := _deny_if_worker("resolve_decision_gate")) is not None:
        return denied
    try:
        resolved = _run_ledger.resolve_ledger_db_path(db_path)
        _run_ledger._check_no_symlink_ancestors(resolved)
        _run_ledger._reject_symlink(resolved, "Ledger DB path")
        if not resolved.exists():
            return {
                "status": "not_found",
                "not_found": True,
                "gate_id": gate_id,
                "error": f"Unknown gate_id: {gate_id}",
            }
        return _run_ledger.resolve_decision_gate(
            gate_id=gate_id,
            decision=decision,
            resolution=resolution,
            resolved_by=resolved_by,
            db_path=resolved,
        )
    except KeyError as exc:
        return {"status": "error", "not_found": True, "error": str(exc)}
    except (ValueError, sqlite3.Error, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def list_needs_you(
    status: str = "pending",
    source: str | None = None,
    limit: int = 50,
    db_path: str | None = None,
) -> dict[str, Any]:
    """List items in the unified Needs You decision gate queue across repos and MORETECH channels.

    :param status: Filter by gate status ('pending', 'approved', 'rejected', 'resolved', 'expired', or 'all').
    :param source: Optional filter by gate source.
    :param limit: Maximum number of items to return (default: 50).
    :param db_path: Optional override path for the SQLite ledger database.
    :returns: Dictionary with count, pending_total, and gate items.
    """
    if (denied := _deny_if_worker("list_needs_you")) is not None:
        return denied
    try:
        if status != "all" and status not in _run_ledger.VALID_GATE_STATUSES:
            raise ValueError(
                f"Invalid gate status {status!r}; expected one of {sorted(_run_ledger.VALID_GATE_STATUSES)} or 'all'"
            )
        if source is not None and source not in _run_ledger.VALID_GATE_SOURCES:
            raise ValueError(
                f"Invalid gate source {source!r}; expected one of {sorted(_run_ledger.VALID_GATE_SOURCES)}"
            )
        eff_limit = _run_ledger._validate_limit(limit)
        resolved = _run_ledger.resolve_ledger_db_path(db_path)
        _run_ledger._check_no_symlink_ancestors(resolved)
        _run_ledger._reject_symlink(resolved, "Ledger DB path")
        if not resolved.exists():
            return {
                "status": "ok",
                "filter_status": status,
                "filter_source": source,
                "count": 0,
                "pending_total": 0,
                "items": [],
            }
        return _run_ledger.list_needs_you(
            status=status,
            source=source,
            limit=eff_limit,
            db_path=resolved,
        )
    except (ValueError, sqlite3.Error, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def list_runs_status(
    repo_path: str | None = None,
    include_completed: bool = False,
    recent_hours: float = 24.0,
    limit: int = 20,
    db_path: str | None = None,
) -> dict[str, Any]:
    """List active and recently finished orchestration runs across repositories.

    :param repo_path: Optional repository path filter.
    :param include_completed: Include completed/failed runs older than recent_hours (default: False).
    :param recent_hours: Lookback window in hours for recently finished runs (default: 24.0).
    :param limit: Maximum runs to return (default: 20).
    :param db_path: Optional override path for the SQLite ledger database.
    :returns: Dictionary grouped into running, recent_finished, needs_you_count, and runs.
    """
    if (denied := _deny_if_worker("list_runs_status")) is not None:
        return denied
    try:
        eff_limit = _run_ledger._validate_limit(limit)
        eff_hours = _run_ledger._validate_finite_hours(recent_hours, name="recent_hours", allow_zero=True)
        resolved = _run_ledger.resolve_ledger_db_path(db_path)
        _run_ledger._check_no_symlink_ancestors(resolved)
        _run_ledger._reject_symlink(resolved, "Ledger DB path")
        if not resolved.exists():
            return {
                "status": "ok",
                "running": [],
                "recent_finished": [],
                "needs_you_count": 0,
                "runs": [],
            }
        return _run_ledger.list_runs_status(
            repo_path=repo_path,
            include_completed=include_completed,
            recent_hours=eff_hours,
            limit=eff_limit,
            db_path=resolved,
        )
    except (ValueError, sqlite3.Error, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def get_engine_health(
    window_hours: float = 24.0,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Summarize engine/model reliability, latency, cooldowns, and effective chain readiness.

    :param window_hours: Sliding telemetry window in hours (default: 24.0).
    :param db_path: Optional override path for the SQLite ledger database.
    :returns: Engine health report containing summary, models, models_by_label, and chains.
    """
    if (denied := _deny_if_worker("get_engine_health")) is not None:
        return denied
    try:
        return _engine_health.get_engine_health(
            window_hours=window_hours,
            db_path=db_path,
        )
    except (ValueError, sqlite3.Error, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def check_memory_hygiene(
    content_or_path: str,
    scope: str = "general",
    is_file: bool = False,
) -> dict[str, Any]:
    """Check text or a bounded non-symlink file for PII and secret violations in O(N) time.

    :param content_or_path: Raw text content, or file path when `is_file=True`.
    :param scope: Hygiene scope ('general', 'repo', or 'moretech').
    :param is_file: When True, read `content_or_path` as a local non-symlink file (<= 512 KiB).
    :returns: Hygiene status ('clean' or 'blocked'), violation categories, and scope.
    """
    try:
        return _memory_guard.check_memory_hygiene(
            content_or_path=content_or_path,
            scope=scope,
            is_file=is_file,
        )
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def quote_untrusted_text(
    label: str,
    text: str,
    escape_dollar: bool = False,
) -> dict[str, Any]:
    """Wrap untrusted text in an inescapable dynamic `<<<...>>>` prompt-injection fence.

    :param label: Short label identifying the untrusted data source (e.g. 'ZaloCRM', 'MEMORY.md').
    :param text: Untrusted text payload to fence.
    :param escape_dollar: Escape `$` as `\\u0024` for Codex skill-trigger safety (default: False).
    :returns: Dictionary with status='ok' and the fenced text string.
    """
    try:
        fenced = _memory_guard.quote_untrusted_text(
            label=label,
            text=text,
            escape_dollar=escape_dollar,
        )
        return {"status": "ok", "fenced": fenced}
    except (ValueError, TypeError) as exc:
        return {"status": "error", "error": str(exc)}


def append_memory_note(
    scope: str,
    kind: str,
    entry: str,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Validate hygiene and atomically append a dated note to durable Markdown memory.

    :param scope: Memory scope ('repo' or 'moretech').
    :param kind: Target file kind ('memory', 'decisions', or 'note:<topic>').
    :param entry: Markdown note line/block (blocked if PII or secrets are detected).
    :param repo_path: Target repository path (required when scope='repo').
    :returns: Write status ('ok' or 'blocked'), path, and any violation categories.
    """
    if (denied := _deny_if_worker("append_memory_note")) is not None:
        return denied
    if os.environ.get("CREW_MORETECH") == "1" and scope != "moretech":
        return {"status": "error", "written": False, "error": "MORETECH: use scope moretech"}
    try:
        return _memory_guard.append_memory_note(
            scope=scope,
            kind=kind,
            entry=entry,
            repo_path=repo_path,
        )
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def audit_secret_hygiene() -> dict[str, Any]:
    """Audit POSIX permissions and symlink status of sensitive local secret files via os.lstat() only.

    Never reads file contents and never mutates file permissions.

    :returns: Audit summary with status ('ok' or 'warning'), checked targets, and issues.
    """
    if (denied := _deny_if_worker("audit_secret_hygiene")) is not None:
        return denied
    try:
        return _memory_guard.audit_secret_hygiene()
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


CLI_TOOLS = (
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
)

if __name__ == "__main__":
    # Same tools as the MCP server, for dispatchers/workers without MCP:
    #   python3 tools.py <tool> '{"arg": value}'
    import sys

    if len(sys.argv) not in (2, 3) or sys.argv[1] not in CLI_TOOLS:
        sys.exit("usage: tools.py <tool> ['<json kwargs>']\ntools: " + ", ".join(CLI_TOOLS))
    tool_name = sys.argv[1]
    if tool_name in DISPATCHER_ONLY_TOOLS:
        denied = _deny_if_worker(tool_name)
        if denied is not None:
            print(json.dumps(denied, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
            sys.exit(1)
    result = globals()[tool_name](**json.loads(sys.argv[2] if len(sys.argv) == 3 else "{}"))
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    sys.exit(
        0
        if result.get("status") not in ("failed", "error", "not_found", "blocked")
        and result.get("valid", True)
        else 1
    )
