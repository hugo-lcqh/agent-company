"""Git worktree lifecycle, repo configuration, APFS clone-copy, and hook trust store.

Pure Python 3.12+ standard library implementation providing:
- `.worktreeinclude` parsing with path safety, symlink escape prevention, gitignore filtering,
  macOS APFS clone-copy (`cp -c`) with standard `shutil` fallback, and copy budget enforcement.
- `.agent-company.json` strict loading (<=256 KiB, no symlink, duplicate-key rejection) with
  `shared_directories` symlinking and safe unlink on cleanup.
- SHA-256 Hook Trust Store (`~/.cache/company-runs/trusted_hooks.json`, mode 0o600) and
  env-scrubbed execution for `scripts.setup` and `scripts.archive`.
- Worktree lifecycle APIs: `create_worktree`, `cleanup_worktree`, `list_task_worktrees`,
  and `reclaim_task_worktrees`.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import plistlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

MAX_WORKTREEINCLUDE_BYTES = 262_144  # 256 KiB
MAX_WORKTREEINCLUDE_PATHS = 1_000
MAX_CONFIG_BYTES = 262_144  # 256 KiB
MAX_SHARED_DIRECTORIES = 100

DEFAULT_COPY_BUDGET_BYTES = 2 * 1024**3  # 2 GiB
DEFAULT_COPY_MAX_ENTRIES = 50_000
MAX_COPY_BUDGET_MB = 4_096  # Hard upper bound (4 GiB)
MAX_COPY_MAX_ENTRIES = 100_000  # Hard upper bound
DEFAULT_WALK_LIMIT_MULTIPLIER = 5
LIST_WORKTREE_WALK_LIMIT = 200_000

APFS_PROBE_TIMEOUT_SEC = 5.0
GIT_CMD_TIMEOUT_SEC = 30.0
CP_FILE_TIMEOUT_SEC = 60.0
CP_DIR_TIMEOUT_SEC = 120.0
DEFAULT_HOOK_TIMEOUT_SEC = 300.0

WORKTREES_DIRNAME = ".orch-worktrees"
RECLAIM_LOCK_FILENAME = ".reclaim.lock"
CONFIG_FILENAME = ".agent-company.json"
INCLUDE_FILENAME = ".worktreeinclude"
TRUST_STORE_ENV = "CREW_TRUSTED_HOOKS_PATH"
RUNS_DIR_ENV = "CREW_RUNS_DIR"

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SENSITIVE_ENV_RE = re.compile(
    r"(^POSTIZ_|^ZALO|KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION|"
    r"^SSH_AUTH_SOCK$|^AWS_|^GCP_|^GOOGLE_APPLICATION|^AZURE_|^ANTHROPIC_|^OPENAI_|"
    r"^GEMINI_|^GITHUB_|^GH_|^NPM_|^PYPI_)",
    re.IGNORECASE,
)
_SAFE_HOOK_ENV_ALLOWLIST = frozenset(
    {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TZ",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "HOMEBREW_PREFIX",
        "HOMEBREW_CELLAR",
        "HOMEBREW_REPOSITORY",
    }
)

_APFS_DEV_CACHE: dict[int, bool] = {}


class RepoConfigError(ValueError):
    """Raised when `.agent-company.json` is malformed, unsafe, or violates schema."""


def clear_apfs_cache() -> None:
    """Clear the cached st_dev -> APFS detection mapping."""
    _APFS_DEV_CACHE.clear()


def normalize_relative_path(raw: str) -> str:
    """Normalize separators, strip leading `./` and trailing `/` without hiding absolute paths."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("/") or text.startswith("\\"):
        return text
    norm = text.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    return norm


def is_safe_relative_path(rel: str) -> bool:
    """Return True iff `rel` is a safe relative path free of traversal, drives, and `.git`."""
    if not isinstance(rel, str) or not rel:
        return False
    if "\x00" in rel:
        return False
    if rel.startswith("/") or rel.startswith("\\"):
        return False
    if _WINDOWS_DRIVE_RE.match(rel):
        return False
    if os.path.isabs(rel):
        return False
    parts = re.split(r"[/\\]", rel)
    if not parts:
        return False
    for seg in parts:
        if seg in ("", ".", ".."):
            return False
        if seg.lower() == ".git":
            return False
    return True


_GIT_ENV_SCRUB_KEYS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"})


def _is_safe_git_ref(ref: str) -> bool:
    """Reject empty refs, leading '-' (option injection), or control/whitespace chars."""
    if not isinstance(ref, str) or not ref:
        return False
    if ref.startswith("-"):
        return False
    if any(ord(ch) < 32 or ch.isspace() for ch in ref):
        return False
    return True


def _resolve_worktrees_base(repo_root: Path) -> tuple[Path | None, str | None]:
    """Validate `.orch-worktrees` under canonical `repo_root` is not a symlink and is a real dir if present."""
    canonical_root = Path(os.path.realpath(repo_root))
    wt_base = canonical_root / WORKTREES_DIRNAME
    try:
        st = os.lstat(wt_base)
    except FileNotFoundError:
        return wt_base, None
    except OSError as exc:
        return None, f"Cannot inspect {wt_base}: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return None, f"Refusing to operate: {wt_base} is a symlink."
    if not stat.S_ISDIR(st.st_mode):
        return None, f"Refusing to operate: {wt_base} is not a real directory."
    if Path(os.path.realpath(wt_base)) != wt_base:
        return None, f"Refusing to operate: {wt_base} resolves outside repository."
    return wt_base, None


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_SCRUB_KEYS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    args: list[str],
    cwd: Path,
    *,
    input_bytes: bytes | None = None,
    text: bool = True,
    timeout: float = GIT_CMD_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[Any]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "check": False,
        "timeout": timeout,
        "env": _git_env(),
    }
    if input_bytes is not None:
        kwargs["input"] = input_bytes
        kwargs["text"] = False
    else:
        kwargs["stdin"] = subprocess.DEVNULL
        kwargs["text"] = text
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
        **kwargs,
    )


def _read_regular_file_bounded(path: Path, max_bytes: int, label: str) -> tuple[bytes | None, str | None]:
    """Read a regular non-symlink file up to `max_bytes` using O_NOFOLLOW when available.

    Returns `(content_bytes, error_message)`. When file does not exist, returns `(None, None)`.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{label}: cannot stat file: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return None, f"{label}: refusing to read symlink."
    if not stat.S_ISREG(st.st_mode):
        return None, f"{label}: not a regular file."
    if st.st_size > max_bytes:
        return None, f"{label}: exceeds maximum size of {max_bytes} bytes."

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{label}: refusing to open file safely: {exc}"

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, f"{label}: not a regular file."
        if fst.st_size > max_bytes:
            return None, f"{label}: exceeds maximum size of {max_bytes} bytes."
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, f"{label}: exceeds maximum size of {max_bytes} bytes."
            chunks.append(chunk)
        return b"".join(chunks), None
    finally:
        os.close(fd)


def _validate_intermediate_parents_within(root: Path, rel: str, real_root: Path) -> tuple[bool, str | None]:
    """Ensure no intermediate parent directory of `root / rel` escapes `real_root` via symlink."""
    parts = rel.split("/")
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return False, f"parent path '{cur}' does not exist"
        except OSError as exc:
            return False, f"cannot stat parent '{cur}': {exc}"
        if stat.S_ISLNK(st.st_mode):
            resolved = Path(os.path.realpath(cur))
            if not resolved.is_relative_to(real_root):
                return False, f"intermediate symlink '{part}' escapes repository root"
        elif not stat.S_ISDIR(st.st_mode):
            return False, f"intermediate path '{part}' is not a directory"
    return True, None


def _validate_source_within_repo(
    repo_root: Path,
    rel: str,
    *,
    allow_top_level_symlink: bool = True,
) -> tuple[Path | None, str | None]:
    """Validate `repo_root / rel` stays inside `realpath(repo_root)` and return resolved source path."""
    if not is_safe_relative_path(rel):
        return None, f"unsafe relative path '{rel}'"

    real_root = Path(os.path.realpath(repo_root))
    ok_parents, parent_err = _validate_intermediate_parents_within(repo_root, rel, real_root)
    if not ok_parents:
        return None, parent_err

    source = repo_root / rel
    try:
        st = os.lstat(source)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"cannot lstat source: {exc}"

    if stat.S_ISLNK(st.st_mode):
        if not allow_top_level_symlink:
            return None, f"source '{rel}' is a symlink (real directory required)"
        real_src = Path(os.path.realpath(source))
        if not real_src.is_relative_to(real_root):
            return None, f"symlink '{rel}' escapes repository root"
        if real_src == real_root:
            return None, f"symlink '{rel}' points to repository root itself"
        if not real_src.exists():
            return None, f"symlink '{rel}' target does not exist"
        rel_target = real_src.relative_to(real_root).as_posix()
        if not is_safe_relative_path(rel_target):
            return None, f"symlink '{rel}' targets unsafe path '{rel_target}'"
        return real_src, None

    real_src = Path(os.path.realpath(source))
    if not real_src.is_relative_to(real_root) or real_src == real_root:
        return None, f"source '{rel}' resolves outside repository root"
    rel_target = real_src.relative_to(real_root).as_posix()
    if not is_safe_relative_path(rel_target):
        return None, f"source '{rel}' resolves to unsafe path '{rel_target}'"
    return real_src, None


def _ensure_safe_parent_dirs(worktree_root: Path, rel: str) -> tuple[bool, str | None]:
    """Create parent directories for `worktree_root / rel` without traversing symlinks."""
    real_wt = Path(os.path.realpath(worktree_root))
    parts = rel.split("/")
    cur = worktree_root
    for part in parts[:-1]:
        cur = cur / part
        if os.path.lexists(cur):
            try:
                st = os.lstat(cur)
            except OSError as exc:
                return False, f"cannot stat parent '{cur}': {exc}"
            if stat.S_ISLNK(st.st_mode):
                return False, f"parent path '{part}' inside worktree is a symlink"
            if not stat.S_ISDIR(st.st_mode):
                return False, f"parent path '{part}' inside worktree is not a directory"
        else:
            try:
                os.mkdir(cur)
            except FileExistsError:
                st = os.lstat(cur)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    return False, f"parent path '{part}' inside worktree is not a real directory"
            except OSError as exc:
                return False, f"failed to create parent directory '{cur}': {exc}"
    if not Path(os.path.realpath(cur)).is_relative_to(real_wt):
        return False, f"parent directory for '{rel}' escapes worktree root"
    return True, None


def resolve_primary_repo_root(repo_path: str | Path = ".") -> tuple[Path | None, str | None]:
    """Resolve the canonical primary checkout root of a git repository."""
    target = Path(repo_path).resolve()
    if not target.exists():
        return None, f"Repository path does not exist: {repo_path}"

    git_check = _run_git(["rev-parse", "--is-inside-work-tree"], target)
    if git_check.returncode != 0:
        return None, f"Current directory is not a git repo: {git_check.stderr.strip()}"

    common_res = _run_git(["rev-parse", "--git-common-dir"], target)
    if common_res.returncode == 0:
        raw_common = common_res.stdout.strip()
        if raw_common:
            common_path = Path(raw_common)
            if not common_path.is_absolute():
                common_path = (target / common_path).resolve()
            else:
                common_path = common_path.resolve()
            if common_path.name == ".git":
                return Path(os.path.realpath(common_path.parent)), None

    top_res = _run_git(["rev-parse", "--show-toplevel"], target)
    if top_res.returncode != 0:
        return None, f"Failed to locate git toplevel: {top_res.stderr.strip()}"
    return Path(os.path.realpath(top_res.stdout.strip())), None


def filter_gitignored_paths(repo_root: Path, rel_paths: list[str]) -> set[str]:
    """Return subset of `rel_paths` that are ignored by git in `repo_root`."""
    if not rel_paths:
        return set()
    payload = b"\0".join(p.encode("utf-8") for p in rel_paths) + b"\0"
    res = _run_git(["check-ignore", "-z", "--stdin"], repo_root, input_bytes=payload)
    # Exit code 0: some ignored; 1: none ignored; >1: error
    if res.returncode not in (0, 1):
        return set()
    ignored: set[str] = set()
    for raw in res.stdout.split(b"\0"):
        if not raw:
            continue
        decoded = raw.decode("utf-8", errors="replace").rstrip("/")
        if decoded:
            ignored.add(decoded)
    return ignored


def parse_worktreeinclude(repo_root: str | Path) -> tuple[list[str], list[str]]:
    """Parse `.worktreeinclude` at `repo_root`, returning `(valid_paths, warnings)`."""
    root = Path(os.path.realpath(repo_root))
    include_file = root / INCLUDE_FILENAME
    warnings: list[str] = []

    raw_bytes, read_err = _read_regular_file_bounded(
        include_file, MAX_WORKTREEINCLUDE_BYTES, INCLUDE_FILENAME
    )
    if read_err is not None:
        warnings.append(read_err)
        return [], warnings
    if raw_bytes is None:
        return [], warnings

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        warnings.append(f"{INCLUDE_FILENAME}: invalid UTF-8 content ({exc}); refusing to read.")
        return [], warnings

    paths: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!") or "*" in line or "?" in line:
            warnings.append(f"{INCLUDE_FILENAME}: ignoring unsupported glob/negation pattern '{line}'.")
            continue
        norm = normalize_relative_path(line)
        if not is_safe_relative_path(norm):
            warnings.append(f"{INCLUDE_FILENAME}: ignoring unsafe path '{line}'.")
            continue
        if norm in seen:
            continue
        if len(paths) >= MAX_WORKTREEINCLUDE_PATHS:
            warnings.append(
                f"{INCLUDE_FILENAME}: exceeded limit of {MAX_WORKTREEINCLUDE_PATHS} paths; "
                "remaining entries truncated."
            )
            break
        seen.add(norm)
        paths.append(norm)

    return paths, warnings


class WorktreeCopyBudget:
    """Track byte, entry, and walk budgets for `.worktreeinclude` copy operations."""

    def __init__(
        self,
        max_bytes: int = DEFAULT_COPY_BUDGET_BYTES,
        max_entries: int = DEFAULT_COPY_MAX_ENTRIES,
        max_walk: int | None = None,
    ) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self.max_entries = max(0, int(max_entries))
        self.max_walk = (
            max(0, int(max_walk))
            if max_walk is not None
            else self.max_entries * DEFAULT_WALK_LIMIT_MULTIPLIER
        )
        self.used_bytes = 0
        self.used_entries = 0
        self.walked_entries = 0

    @property
    def remaining_bytes(self) -> int:
        return max(0, self.max_bytes - self.used_bytes)

    @property
    def remaining_entries(self) -> int:
        return max(0, self.max_entries - self.used_entries)

    def can_charge_entries(self, count: int) -> bool:
        return count >= 0 and (self.used_entries + count) <= self.max_entries

    def charge_entries(self, count: int) -> bool:
        if not self.can_charge_entries(count):
            return False
        self.used_entries += count
        return True

    def can_charge_bytes(self, num_bytes: int) -> bool:
        return num_bytes >= 0 and (self.used_bytes + num_bytes) <= self.max_bytes

    def charge_bytes(self, num_bytes: int) -> bool:
        if not self.can_charge_bytes(num_bytes):
            return False
        self.used_bytes += num_bytes
        return True

    def measure_path(self, target: Path) -> tuple[int, int, bool]:
        """Measure `(bytes, entries, walk_exceeded)` using `os.lstat` without following nested symlinks."""
        try:
            root_st = os.lstat(target)
        except OSError:
            return 0, 0, False

        self.walked_entries += 1
        if self.walked_entries > self.max_walk:
            return 0, 0, True

        if stat.S_ISREG(root_st.st_mode):
            return root_st.st_size, 1, False
        if stat.S_ISLNK(root_st.st_mode):
            return 0, 1, False
        if not stat.S_ISDIR(root_st.st_mode):
            return 0, 0, False

        total_bytes = 0
        entry_count = 1
        stack: list[Path] = [target]
        while stack:
            cur_dir = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        self.walked_entries += 1
                        if self.walked_entries > self.max_walk:
                            return total_bytes, entry_count, True
                        entry_count += 1
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(Path(entry.path))
                        elif stat.S_ISREG(st.st_mode):
                            total_bytes += st.st_size
            except OSError:
                continue

        return total_bytes, entry_count, False

    def to_dict(self) -> dict[str, int]:
        return {
            "max_bytes": self.max_bytes,
            "used_bytes": self.used_bytes,
            "max_entries": self.max_entries,
            "used_entries": self.used_entries,
            "max_walk": self.max_walk,
            "walked_entries": self.walked_entries,
        }


def is_apfs_volume(path: Path) -> bool:
    """Detect whether `path` resides on a macOS APFS volume (cached per st_dev)."""
    if sys.platform != "darwin":
        return False
    try:
        st_dev = os.stat(path).st_dev
    except OSError:
        return False

    cached = _APFS_DEV_CACHE.get(st_dev)
    if cached is not None:
        return cached

    is_apfs = False
    try:
        df_res = subprocess.run(
            ["df", "-P", str(path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=APFS_PROBE_TIMEOUT_SEC,
        )
        lines = df_res.stdout.splitlines() if df_res.returncode == 0 else []
        if len(lines) >= 2:
            device = lines[1].split()[0]
            du_res = subprocess.run(
                ["diskutil", "info", "-plist", device],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=APFS_PROBE_TIMEOUT_SEC,
            )
            if du_res.returncode == 0 and du_res.stdout:
                info = plistlib.loads(du_res.stdout)
                if isinstance(info, dict):
                    fs_name = str(info.get("FilesystemName", ""))
                    fs_type = str(info.get("FilesystemType", ""))
                    is_apfs = fs_name.upper() == "APFS" or fs_type.lower() == "apfs"
    except (OSError, subprocess.SubprocessError, ValueError, plistlib.InvalidFileException):
        is_apfs = False

    _APFS_DEV_CACHE[st_dev] = is_apfs
    return is_apfs


def _can_apfs_clone(real_src: Path, worktree_parent: Path) -> bool:
    if sys.platform != "darwin":
        return False
    if not os.path.exists("/bin/cp"):
        return False
    try:
        src_dev = os.stat(real_src).st_dev
        dst_dev = os.stat(worktree_parent).st_dev
    except OSError:
        return False
    if src_dev != dst_dev:
        return False
    return is_apfs_volume(worktree_parent)


def _verify_regular_file_nofollow(path: Path) -> bool:
    """Confirm `path` is a regular non-symlink file via `O_NOFOLLOW` + `fstat`."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode)
    finally:
        os.close(fd)


def _dir_contains_special_files(root_dir: Path, *, max_walk: int = DEFAULT_COPY_MAX_ENTRIES * 5) -> bool:
    """Return True if `root_dir` contains any FIFO, socket, or device file (without opening them)."""
    walked = 0
    stack: list[Path] = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    walked += 1
                    if walked > max_walk:
                        return True
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    mode = st.st_mode
                    if stat.S_ISDIR(mode):
                        stack.append(Path(entry.path))
                    elif not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                        return True
        except OSError:
            continue
    return False


def _ignore_special_files(directory: str, names: list[str]) -> set[str]:
    """`shutil.copytree` ignore callback that skips FIFOs, sockets, and device nodes."""
    ignored: set[str] = set()
    for name in names:
        try:
            st = os.lstat(os.path.join(directory, name))
        except OSError:
            continue
        mode = st.st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            ignored.add(name)
    return ignored


def _safe_fallback_copy_file(real_src: Path, dst: Path) -> tuple[str, str | None]:
    """Copy a regular file atomically using O_NOFOLLOW + temp file + `os.link` (never follows symlink dst).

    Returns `(outcome, error)` where outcome is `'copied' | 'exists' | 'failed'`.
    """
    src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        src_fd = os.open(real_src, src_flags)
    except OSError as exc:
        return "failed", str(exc)

    tmp_path = dst.parent / f".wt-copy-{os.getpid()}-{secrets.token_hex(6)}.tmp"
    dst_fd: int | None = None
    try:
        src_st = os.fstat(src_fd)
        if not stat.S_ISREG(src_st.st_mode):
            return "failed", "source is not a regular file"

        mode = stat.S_IMODE(src_st.st_mode) & 0o777
        dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        dst_fd = os.open(tmp_path, dst_flags, mode)
        while True:
            chunk = os.read(src_fd, 65536)
            if not chunk:
                break
            view = memoryview(chunk)
            written = 0
            while written < len(view):
                written += os.write(dst_fd, view[written:])
        try:
            os.fchmod(dst_fd, mode)
        except OSError:
            pass
        os.close(dst_fd)
        dst_fd = None

        try:
            os.utime(tmp_path, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
        except OSError:
            pass

        try:
            os.link(tmp_path, dst)
            return "copied", None
        except FileExistsError:
            return "exists", None
    except OSError as exc:
        return "failed", str(exc)
    finally:
        os.close(src_fd)
        if dst_fd is not None:
            os.close(dst_fd)
        if os.path.lexists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _apfs_clone_file(real_src: Path, dst: Path) -> tuple[str, str | None]:
    """APFS clone a regular file via `/bin/cp -c` to temp + `os.link`.

    Returns `(outcome, error)` where outcome is `'cloned' | 'exists' | 'failed'`.
    """
    if not _verify_regular_file_nofollow(real_src):
        return "failed", "source is not a regular non-symlink file"

    tmp_clone = dst.parent / f".wt-clone-{os.getpid()}-{secrets.token_hex(6)}.tmp"
    try:
        res = subprocess.run(
            ["/bin/cp", "-c", str(real_src), str(tmp_clone)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=CP_FILE_TIMEOUT_SEC,
        )
        if res.returncode != 0:
            return "failed", (res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")
        try:
            os.link(tmp_clone, dst)
            return "cloned", None
        except FileExistsError:
            return "exists", None
    except (OSError, subprocess.SubprocessError) as exc:
        return "failed", str(exc)
    finally:
        if os.path.lexists(tmp_clone):
            try:
                os.unlink(tmp_clone)
            except OSError:
                pass


def _apfs_clone_dir(real_src: Path, dst: Path) -> tuple[str, str | None]:
    """APFS clone a directory via `os.mkdir` + `/bin/cp -P -n -c -R`.

    Returns `(outcome, error)` where outcome is `'cloned' | 'exists' | 'failed'`.
    """
    try:
        src_st = os.lstat(real_src)
    except OSError as exc:
        return "failed", str(exc)
    if not stat.S_ISDIR(src_st.st_mode):
        return "failed", "source is not a regular directory"
    if _dir_contains_special_files(real_src):
        return "failed", "source directory contains special files"

    try:
        os.mkdir(dst)
    except FileExistsError:
        return "exists", None
    except OSError as exc:
        return "failed", str(exc)

    try:
        res = subprocess.run(
            ["/bin/cp", "-P", "-n", "-c", "-R", f"{real_src}/.", str(dst)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=CP_DIR_TIMEOUT_SEC,
        )
        if res.returncode != 0:
            shutil.rmtree(dst, ignore_errors=True)
            return "failed", (res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")
        return "cloned", None
    except (OSError, subprocess.SubprocessError) as exc:
        shutil.rmtree(dst, ignore_errors=True)
        return "failed", str(exc)


def apply_worktreeinclude(
    repo_root: str | Path,
    worktree_dir: str | Path,
    *,
    budget: WorktreeCopyBudget | None = None,
) -> dict[str, Any]:
    """Copy gitignored entries listed in `.worktreeinclude` from `repo_root` to `worktree_dir`."""
    root = Path(os.path.realpath(repo_root))
    wt_dir = Path(os.path.realpath(worktree_dir))
    active_budget = budget if budget is not None else WorktreeCopyBudget()

    rel_paths, warnings = parse_worktreeinclude(root)
    copied: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    if not rel_paths:
        return {
            "copied": copied,
            "skipped": skipped,
            "warnings": warnings,
            "budget": active_budget.to_dict(),
        }

    validated: list[tuple[str, Path]] = []
    for rel in rel_paths:
        real_src, err = _validate_source_within_repo(root, rel, allow_top_level_symlink=True)
        if err == "missing":
            skipped.append({"path": rel, "reason": "missing"})
            continue
        if real_src is None:
            warnings.append(f".worktreeinclude: rejected '{rel}': {err}")
            skipped.append({"path": rel, "reason": "unsafe"})
            continue
        validated.append((rel, real_src))

    if not validated:
        return {
            "copied": copied,
            "skipped": skipped,
            "warnings": warnings,
            "budget": active_budget.to_dict(),
        }

    ignored_set = filter_gitignored_paths(root, [rel for rel, _ in validated])

    for rel, real_src in validated:
        if rel not in ignored_set:
            skipped.append({"path": rel, "reason": "not_gitignored"})
            continue

        dst = wt_dir / rel
        if os.path.lexists(dst):
            skipped.append({"path": rel, "reason": "destination_exists"})
            continue

        try:
            src_st = os.lstat(real_src)
        except OSError as exc:
            warnings.append(f".worktreeinclude: cannot stat '{rel}': {exc}")
            skipped.append({"path": rel, "reason": "stat_failed"})
            continue

        is_file = stat.S_ISREG(src_st.st_mode)
        is_dir = stat.S_ISDIR(src_st.st_mode)
        if not (is_file or is_dir):
            warnings.append(f".worktreeinclude: skipping special non-file/dir '{rel}'.")
            skipped.append({"path": rel, "reason": "unsupported_type"})
            continue

        measured_bytes, entry_count, walk_exceeded = active_budget.measure_path(real_src)
        if walk_exceeded:
            warnings.append(
                f".worktreeinclude: skipping '{rel}' because walk limit "
                f"({active_budget.max_walk} entries) was exceeded."
            )
            skipped.append({"path": rel, "reason": "walk_limit_exceeded"})
            continue

        if not active_budget.can_charge_entries(entry_count):
            warnings.append(
                f".worktreeinclude: skipping '{rel}' because entry budget "
                f"({active_budget.used_entries}+{entry_count} > {active_budget.max_entries}) was exceeded."
            )
            skipped.append({"path": rel, "reason": "entry_budget_exceeded"})
            continue

        ok_parent, parent_err = _ensure_safe_parent_dirs(wt_dir, rel)
        if not ok_parent:
            warnings.append(f".worktreeinclude: skipping '{rel}': {parent_err}")
            skipped.append({"path": rel, "reason": "unsafe_destination_parent"})
            continue

        if os.path.lexists(dst):
            skipped.append({"path": rel, "reason": "destination_exists"})
            continue

        used_apfs = False
        if _can_apfs_clone(real_src, wt_dir.parent):
            outcome, _clone_err = (
                _apfs_clone_file(real_src, dst) if is_file else _apfs_clone_dir(real_src, dst)
            )
            if outcome == "exists":
                skipped.append({"path": rel, "reason": "destination_exists"})
                continue
            if outcome == "cloned":
                active_budget.charge_entries(entry_count)
                copied.append(
                    {
                        "path": rel,
                        "method": "apfs_clone",
                        "bytes": 0,
                        "measured_bytes": measured_bytes,
                        "entries": entry_count,
                    }
                )
                used_apfs = True

        if used_apfs:
            continue

        # Standard fallback copy (charges byte budget)
        if not active_budget.can_charge_bytes(measured_bytes):
            warnings.append(
                f".worktreeinclude: skipping '{rel}' because byte budget "
                f"({active_budget.used_bytes}+{measured_bytes} > {active_budget.max_bytes}) was exceeded."
            )
            skipped.append({"path": rel, "reason": "byte_budget_exceeded"})
            continue

        try:
            if is_file:
                outcome, copy_err = _safe_fallback_copy_file(real_src, dst)
                if outcome == "exists":
                    skipped.append({"path": rel, "reason": "destination_exists"})
                    continue
                if outcome != "copied":
                    warnings.append(f".worktreeinclude: failed copying '{rel}': {copy_err}")
                    skipped.append({"path": rel, "reason": "copy_failed"})
                    continue
            else:
                shutil.copytree(
                    str(real_src),
                    str(dst),
                    symlinks=True,
                    dirs_exist_ok=False,
                    ignore=_ignore_special_files,
                )
        except FileExistsError:
            skipped.append({"path": rel, "reason": "destination_exists"})
            continue
        except OSError as exc:
            warnings.append(f".worktreeinclude: failed copying '{rel}': {exc}")
            skipped.append({"path": rel, "reason": "copy_failed"})
            continue

        active_budget.charge_entries(entry_count)
        active_budget.charge_bytes(measured_bytes)
        copied.append(
            {
                "path": rel,
                "method": "copy",
                "bytes": measured_bytes,
                "measured_bytes": measured_bytes,
                "entries": entry_count,
            }
        )

    return {
        "copied": copied,
        "skipped": skipped,
        "warnings": warnings,
        "budget": active_budget.to_dict(),
    }


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise RepoConfigError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _default_repo_config() -> dict[str, Any]:
    return {
        "exists": False,
        "version": 1,
        "worktree": {
            "shared_directories": [],
            "include_copy_budget_mb": 2048,
            "include_max_entries": DEFAULT_COPY_MAX_ENTRIES,
        },
        "scripts": {
            "setup": None,
            "archive": None,
        },
        "gate": {
            "secret_scan": True,
            "lint_command": None,
            "typecheck_command": None,
            "max_new_file_lines": None,
            "ratchet_baseline_file": None,
        },
        "warnings": [],
    }


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_real_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def load_repo_config(repo_root: str | Path) -> dict[str, Any]:
    """Load and validate `.agent-company.json` from `repo_root`.

    Raises `RepoConfigError` (a `ValueError` subclass) if the file is a symlink,
    exceeds 256 KiB, contains duplicate JSON keys, invalid JSON, or invalid schema.
    """
    root = Path(os.path.realpath(repo_root))
    cfg_path = root / CONFIG_FILENAME
    raw_bytes, read_err = _read_regular_file_bounded(cfg_path, MAX_CONFIG_BYTES, CONFIG_FILENAME)
    if read_err is not None:
        raise RepoConfigError(read_err)
    if raw_bytes is None:
        return _default_repo_config()

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RepoConfigError(f"{CONFIG_FILENAME}: invalid UTF-8: {exc}") from exc

    try:
        parsed = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
    except RepoConfigError:
        raise
    except json.JSONDecodeError as exc:
        raise RepoConfigError(f"{CONFIG_FILENAME}: invalid JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise RepoConfigError(f"{CONFIG_FILENAME}: root value must be a JSON object.")

    version = parsed.get("version")
    if not _is_real_int(version) or version != 1:
        raise RepoConfigError(f"{CONFIG_FILENAME}: 'version' must be integer 1.")

    cfg = _default_repo_config()
    cfg["exists"] = True
    warnings: list[str] = []

    # worktree section
    wt_raw = parsed.get("worktree", {})
    if not isinstance(wt_raw, dict):
        raise RepoConfigError(f"{CONFIG_FILENAME}: 'worktree' must be an object.")

    if "shared_directories" in wt_raw:
        sd_raw = wt_raw["shared_directories"]
        if not isinstance(sd_raw, list) or not all(isinstance(x, str) for x in sd_raw):
            raise RepoConfigError(f"{CONFIG_FILENAME}: 'worktree.shared_directories' must be a list of strings.")
        cleaned_dirs: list[str] = []
        seen_dirs: set[str] = set()
        for raw_dir in sd_raw:
            norm = normalize_relative_path(raw_dir)
            if not norm:
                warnings.append(f"{CONFIG_FILENAME}: ignoring empty shared_directories entry.")
                continue
            if norm in seen_dirs:
                continue
            if len(cleaned_dirs) >= MAX_SHARED_DIRECTORIES:
                warnings.append(
                    f"{CONFIG_FILENAME}: 'worktree.shared_directories' exceeded limit of "
                    f"{MAX_SHARED_DIRECTORIES}; remaining entries truncated."
                )
                break
            seen_dirs.add(norm)
            cleaned_dirs.append(norm)
        cfg["worktree"]["shared_directories"] = cleaned_dirs

    if "include_copy_budget_mb" in wt_raw:
        mb_val = wt_raw["include_copy_budget_mb"]
        if not _is_real_number(mb_val) or mb_val < 0:
            raise RepoConfigError(
                f"{CONFIG_FILENAME}: 'worktree.include_copy_budget_mb' must be a non-negative finite number."
            )
        if mb_val > MAX_COPY_BUDGET_MB:
            raise RepoConfigError(
                f"{CONFIG_FILENAME}: 'worktree.include_copy_budget_mb' ({mb_val}) exceeds maximum allowed "
                f"{MAX_COPY_BUDGET_MB} MB."
            )
        cfg["worktree"]["include_copy_budget_mb"] = mb_val

    if "include_max_entries" in wt_raw:
        ent_val = wt_raw["include_max_entries"]
        if not _is_real_int(ent_val) or ent_val < 0:
            raise RepoConfigError(
                f"{CONFIG_FILENAME}: 'worktree.include_max_entries' must be a non-negative integer."
            )
        if ent_val > MAX_COPY_MAX_ENTRIES:
            raise RepoConfigError(
                f"{CONFIG_FILENAME}: 'worktree.include_max_entries' ({ent_val}) exceeds maximum allowed "
                f"{MAX_COPY_MAX_ENTRIES}."
            )
        cfg["worktree"]["include_max_entries"] = ent_val

    # scripts section
    scripts_raw = parsed.get("scripts", {})
    if not isinstance(scripts_raw, dict):
        raise RepoConfigError(f"{CONFIG_FILENAME}: 'scripts' must be an object.")
    for hook_name in ("setup", "archive"):
        if hook_name in scripts_raw:
            val = scripts_raw[hook_name]
            if val is not None and not isinstance(val, str):
                raise RepoConfigError(f"{CONFIG_FILENAME}: 'scripts.{hook_name}' must be a string or null.")
            cfg["scripts"][hook_name] = val.strip() if isinstance(val, str) and val.strip() else None

    # gate section (preserved for Phase 3)
    gate_raw = parsed.get("gate", {})
    if not isinstance(gate_raw, dict):
        raise RepoConfigError(f"{CONFIG_FILENAME}: 'gate' must be an object.")
    if "secret_scan" in gate_raw:
        if not isinstance(gate_raw["secret_scan"], bool):
            raise RepoConfigError(f"{CONFIG_FILENAME}: 'gate.secret_scan' must be a boolean.")
        cfg["gate"]["secret_scan"] = gate_raw["secret_scan"]
    for str_field in ("lint_command", "typecheck_command", "ratchet_baseline_file"):
        if str_field in gate_raw:
            val = gate_raw[str_field]
            if val is not None and not isinstance(val, str):
                raise RepoConfigError(f"{CONFIG_FILENAME}: 'gate.{str_field}' must be a string or null.")
            cfg["gate"][str_field] = val
    if "max_new_file_lines" in gate_raw:
        val = gate_raw["max_new_file_lines"]
        if val is not None and (not _is_real_int(val) or val <= 0):
            raise RepoConfigError(
                f"{CONFIG_FILENAME}: 'gate.max_new_file_lines' must be a positive integer or null."
            )
        cfg["gate"]["max_new_file_lines"] = val

    cfg["warnings"] = warnings
    return cfg


def apply_shared_directories(
    repo_root: str | Path,
    worktree_dir: str | Path,
    shared_directories: list[str],
) -> dict[str, Any]:
    """Create symlinks in `worktree_dir` pointing to gitignored real directories in `repo_root`."""
    root = Path(os.path.realpath(repo_root))
    wt_dir = Path(os.path.realpath(worktree_dir))
    linked: list[str] = []
    skipped: list[dict[str, str]] = []
    warnings: list[str] = []

    if not shared_directories:
        return {"linked": linked, "skipped": skipped, "warnings": warnings}

    candidates: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for raw in shared_directories:
        norm = normalize_relative_path(raw)
        if not is_safe_relative_path(norm):
            warnings.append(f"shared_directories: rejecting unsafe path '{raw}'.")
            skipped.append({"path": raw, "reason": "unsafe"})
            continue
        if norm in seen:
            continue
        if len(candidates) >= MAX_SHARED_DIRECTORIES:
            warnings.append(
                f"shared_directories: exceeded limit of {MAX_SHARED_DIRECTORIES}; truncating."
            )
            break
        seen.add(norm)

        real_src, err = _validate_source_within_repo(root, norm, allow_top_level_symlink=False)
        if err == "missing":
            skipped.append({"path": norm, "reason": "missing"})
            continue
        if real_src is None:
            warnings.append(f"shared_directories: rejecting '{norm}': {err}")
            skipped.append({"path": norm, "reason": "unsafe"})
            continue
        try:
            st = os.lstat(root / norm)
        except OSError as exc:
            warnings.append(f"shared_directories: cannot stat '{norm}': {exc}")
            skipped.append({"path": norm, "reason": "stat_failed"})
            continue
        if not stat.S_ISDIR(st.st_mode):
            warnings.append(f"shared_directories: '{norm}' is not a real directory.")
            skipped.append({"path": norm, "reason": "not_directory"})
            continue
        candidates.append((norm, real_src))

    if not candidates:
        return {"linked": linked, "skipped": skipped, "warnings": warnings}

    ignored_set = filter_gitignored_paths(root, [rel for rel, _ in candidates])

    for rel, real_src in candidates:
        if rel not in ignored_set:
            warnings.append(f"shared_directories: skipping '{rel}' because it is not gitignored.")
            skipped.append({"path": rel, "reason": "not_gitignored"})
            continue

        dst = wt_dir / rel
        if os.path.lexists(dst):
            skipped.append({"path": rel, "reason": "destination_exists"})
            continue

        ok_parent, parent_err = _ensure_safe_parent_dirs(wt_dir, rel)
        if not ok_parent:
            warnings.append(f"shared_directories: skipping '{rel}': {parent_err}")
            skipped.append({"path": rel, "reason": "unsafe_destination_parent"})
            continue

        if os.path.lexists(dst):
            skipped.append({"path": rel, "reason": "destination_exists"})
            continue

        try:
            os.symlink(str(real_src), str(dst), target_is_directory=True)
            linked.append(rel)
        except FileExistsError:
            skipped.append({"path": rel, "reason": "destination_exists"})
        except OSError as exc:
            warnings.append(f"shared_directories: failed to symlink '{rel}': {exc}")
            skipped.append({"path": rel, "reason": "symlink_failed"})

    return {"linked": linked, "skipped": skipped, "warnings": warnings}


def unlink_shared_directories(
    worktree_dir: str | Path,
    shared_directories: list[str],
) -> tuple[list[str], list[str]]:
    """Safely unlink `shared_directories` symlinks inside `worktree_dir` without touching targets."""
    wt_dir = Path(os.path.realpath(worktree_dir))
    unlinked: list[str] = []
    warnings: list[str] = []

    for raw in shared_directories[:MAX_SHARED_DIRECTORIES]:
        norm = normalize_relative_path(raw)
        if not is_safe_relative_path(norm):
            continue
        ok_parents, _ = _validate_intermediate_parents_within(wt_dir, norm, wt_dir)
        if not ok_parents:
            continue
        dst = wt_dir / norm
        try:
            st = os.lstat(dst)
        except FileNotFoundError:
            continue
        except OSError as exc:
            warnings.append(f"shared_directories cleanup: cannot lstat '{norm}': {exc}")
            continue
        if stat.S_ISLNK(st.st_mode):
            try:
                dst.unlink()
                unlinked.append(norm)
            except OSError as exc:
                warnings.append(f"shared_directories cleanup: failed to unlink '{norm}': {exc}")

    return unlinked, warnings


# ---------------------------------------------------------------------------
# Hook Trust Store & Execution
# ---------------------------------------------------------------------------


def resolve_trust_store_path(trust_store_path: str | Path | None = None) -> Path:
    """Resolve the path to `trusted_hooks.json` with env override support."""
    if trust_store_path is not None:
        return Path(trust_store_path).expanduser()
    env_override = os.environ.get(TRUST_STORE_ENV, "").strip()
    if env_override:
        return Path(env_override).expanduser()
    runs_dir = os.environ.get(RUNS_DIR_ENV, "").strip()
    if runs_dir:
        return Path(runs_dir).expanduser() / "trusted_hooks.json"
    return Path.home() / ".cache" / "company-runs" / "trusted_hooks.json"


def compute_hook_sha256(repo_root: str | Path, hook_kind: str, script: str) -> str:
    """Compute canonical SHA-256 hash for a repo hook script."""
    canonical_repo_root = str(Path(os.path.realpath(repo_root)))
    payload = f"{canonical_repo_root}\n{hook_kind}\n{script.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def script_preview(script: str, max_len: int = 200) -> str:
    """Return a compact, single-line preview of a hook script."""
    compact = " ".join(script.strip().splitlines())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3] + "..."


def _load_trust_store(store_path: Path) -> dict[str, Any]:
    raw_bytes, read_err = _read_regular_file_bounded(store_path, MAX_CONFIG_BYTES, "trusted_hooks.json")
    if read_err is not None or raw_bytes is None:
        return {"version": 1, "hooks": {}}
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"version": 1, "hooks": {}}
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return {"version": 1, "hooks": {}}
    return data


def _write_trust_store_atomic(store_path: Path, data: dict[str, Any]) -> None:
    parent = store_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)

    if os.path.lexists(store_path) and os.path.islink(store_path):
        raise ValueError(f"Refusing to write trust store symlink: {store_path}")

    encoded = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path = parent / f".trusted_hooks.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, store_path)
        os.chmod(store_path, 0o600)
    except Exception:
        if os.path.lexists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def is_hook_trusted(
    repo_root: str | Path,
    hook_kind: str,
    script: str,
    *,
    trust_store_path: str | Path | None = None,
) -> bool:
    """Return True if the exact `(repo_root, hook_kind, script)` hash is stored as trusted."""
    store_path = resolve_trust_store_path(trust_store_path)
    digest = compute_hook_sha256(repo_root, hook_kind, script)
    data = _load_trust_store(store_path)
    return digest in data.get("hooks", {})


def has_any_trusted_hook(
    repo_root: str | Path,
    hook_kind: str,
    *,
    trust_store_path: str | Path | None = None,
) -> bool:
    """Return True if any hash for `(canonical_repo_root, hook_kind)` exists in the trust store."""
    store_path = resolve_trust_store_path(trust_store_path)
    canonical_root = str(Path(os.path.realpath(repo_root)))
    data = _load_trust_store(store_path)
    for meta in data.get("hooks", {}).values():
        if (
            isinstance(meta, dict)
            and meta.get("repo_root") == canonical_root
            and meta.get("hook_kind") == hook_kind
        ):
            return True
    return False


def trust_hook(
    repo_root: str | Path,
    hook_kind: str,
    script: str,
    *,
    trust_store_path: str | Path | None = None,
) -> str:
    """Persist approval for `(repo_root, hook_kind, script)` in the trust store and return SHA-256."""
    store_path = resolve_trust_store_path(trust_store_path)
    parent = store_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)

    canonical_root = str(Path(os.path.realpath(repo_root)))
    digest = compute_hook_sha256(canonical_root, hook_kind, script)

    lock_path = parent / ".trusted_hooks.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = _load_trust_store(store_path)
        hooks = data.setdefault("hooks", {})
        hooks[digest] = {
            "repo_root": canonical_root,
            "hook_kind": hook_kind,
            "script_preview": script_preview(script),
            "trusted_at": time.time(),
        }
        data["version"] = 1
        _write_trust_store_atomic(store_path, data)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    return digest


def build_hook_env(
    repo_root: str | Path,
    worktree_dir: str | Path,
    task_id: str,
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a scrubbed environment dict for hook scripts."""
    source_env = os.environ if base_env is None else base_env
    scrubbed: dict[str, str] = {}
    for key, value in source_env.items():
        if key not in _SAFE_HOOK_ENV_ALLOWLIST:
            continue
        if _SENSITIVE_ENV_RE.search(key):
            continue
        scrubbed[key] = value

    scrubbed["GIT_TERMINAL_PROMPT"] = "0"
    scrubbed["CREW_ROOT_PATH"] = str(Path(os.path.realpath(repo_root)))
    scrubbed["CREW_WORKTREE_PATH"] = str(Path(os.path.realpath(worktree_dir)))
    scrubbed["CREW_TASK_ID"] = task_id
    return scrubbed


def run_hook_script(
    script: str,
    *,
    repo_root: str | Path,
    worktree_dir: str | Path,
    task_id: str,
    hook_kind: str,
    timeout: float = DEFAULT_HOOK_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Execute a setup/archive hook via `bash -euo pipefail -c` in a scrubbed environment."""
    wt_dir = Path(os.path.realpath(worktree_dir))
    env = build_hook_env(repo_root, wt_dir, task_id)
    digest = compute_hook_sha256(repo_root, hook_kind, script)
    preview = script_preview(script)

    try:
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script],
            cwd=str(wt_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return {
            "status": "ok" if res.returncode == 0 else "failed",
            "returncode": res.returncode,
            "stdout_preview": (res.stdout or "")[-2000:],
            "stderr_preview": (res.stderr or "")[-2000:],
            "sha256": digest,
            "preview": preview,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "status": "timeout",
            "returncode": -1,
            "stdout_preview": (exc.stdout or "")[-2000:] if isinstance(exc.stdout, str) else "",
            "stderr_preview": f"Hook '{hook_kind}' timed out after {timeout}s.",
            "sha256": digest,
            "preview": preview,
        }
    except OSError as exc:
        return {
            "status": "failed",
            "returncode": -1,
            "stdout_preview": "",
            "stderr_preview": str(exc),
            "sha256": digest,
            "preview": preview,
        }


def _worktree_trust_mismatch(repo_root: Path, worktree_dir: Path) -> str | None:
    """Return why the checkout cannot run a trusted hook, or None if it can."""
    if not _has_existing_gitdir(worktree_dir):
        return "could not verify worktree HEAD"

    try:
        head = _run_git(["rev-parse", "--verify", "HEAD"], worktree_dir)
        if head.returncode != 0:
            return "could not verify worktree HEAD"
        ancestry = _run_git(["merge-base", "--is-ancestor", head.stdout.strip(), "HEAD"], repo_root)
        if ancestry.returncode == 1:
            return "worktree HEAD is not an ancestor of primary HEAD"
        if ancestry.returncode != 0:
            return "could not verify worktree HEAD ancestry"

        # ponytail: Submodules and clean filters remain a trust risk.
        if _worktree_has_changes(worktree_dir, untracked_files="normal"):
            return "worktree has tracked changes or untracked files"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not verify worktree trust: {exc}"
    return None


def _evaluate_and_run_setup_hook(
    *,
    repo_root: Path,
    worktree_dir: Path,
    task_id: str,
    primary_setup: str | None,
    setup_policy: str,
    trust_setup: bool,
    trust_store_path: str | Path | None,
    hook_timeout: float,
    warnings: list[str],
) -> dict[str, Any]:
    try:
        wt_cfg = load_repo_config(worktree_dir)
    except RepoConfigError as exc:
        warnings.append(f"Worktree {CONFIG_FILENAME} is invalid: {exc}")
        if setup_policy == "skip":
            return {"setup_status": "skipped"}
        return {"setup_status": "skipped_trust_mismatch"}

    if wt_cfg["exists"]:
        effective_setup = wt_cfg["scripts"]["setup"]
    else:
        effective_setup = primary_setup

    if not effective_setup:
        return {"setup_status": "none"}

    digest = compute_hook_sha256(repo_root, "setup", effective_setup)
    preview = script_preview(effective_setup)

    if setup_policy == "skip":
        return {
            "setup_status": "skipped",
            "setup_sha256": digest,
            "setup_preview": preview,
        }

    if setup_policy == "if_trusted":
        primary_differs = (primary_setup or "").strip() != effective_setup.strip()
        if primary_differs:
            warnings.append("Setup hook in worktree differs from primary checkout; skipping (trust mismatch).")
            return {
                "setup_status": "skipped_trust_mismatch",
                "setup_sha256": digest,
                "setup_preview": preview,
            }
        effective_trusted = is_hook_trusted(
            repo_root, "setup", effective_setup, trust_store_path=trust_store_path
        )
        if not effective_trusted:
            status = (
                "skipped_trust_mismatch"
                if has_any_trusted_hook(repo_root, "setup", trust_store_path=trust_store_path)
                else "skipped_untrusted"
            )
            return {
                "setup_status": status,
                "setup_sha256": digest,
                "setup_preview": preview,
            }
        if mismatch := _worktree_trust_mismatch(repo_root, worktree_dir):
            warnings.append(f"Skipping trusted setup hook: {mismatch}.")
            return {
                "setup_status": "skipped_trust_mismatch",
                "setup_sha256": digest,
                "setup_preview": preview,
            }
        result = run_hook_script(
            effective_setup,
            repo_root=repo_root,
            worktree_dir=worktree_dir,
            task_id=task_id,
            hook_kind="setup",
            timeout=hook_timeout,
        )
        return {
            "setup_status": result["status"],
            "setup_sha256": digest,
            "setup_preview": preview,
            "setup_result": result,
        }

    # setup_policy == "run"
    if trust_setup:
        trust_hook(repo_root, "setup", effective_setup, trust_store_path=trust_store_path)
    result = run_hook_script(
        effective_setup,
        repo_root=repo_root,
        worktree_dir=worktree_dir,
        task_id=task_id,
        hook_kind="setup",
        timeout=hook_timeout,
    )
    return {
        "setup_status": result["status"],
        "setup_sha256": digest,
        "setup_preview": preview,
        "setup_result": result,
    }


def _evaluate_and_run_archive_hook(
    *,
    repo_root: Path,
    worktree_dir: Path,
    task_id: str,
    primary_archive: str | None,
    run_archive: bool,
    trust_archive: bool,
    require_trusted_archive: bool,
    trust_store_path: str | Path | None,
    hook_timeout: float,
    warnings: list[str],
) -> dict[str, Any]:
    if not run_archive:
        return {"archive_status": "skipped" if primary_archive else "none"}

    try:
        wt_cfg = load_repo_config(worktree_dir)
    except RepoConfigError as exc:
        warnings.append(f"Worktree {CONFIG_FILENAME} is invalid during cleanup: {exc}")
        return {"archive_status": "skipped_trust_mismatch"}

    effective_archive = wt_cfg["scripts"]["archive"] if wt_cfg["exists"] else primary_archive
    if not effective_archive:
        return {"archive_status": "none"}

    digest = compute_hook_sha256(repo_root, "archive", effective_archive)
    preview = script_preview(effective_archive)

    primary_differs = (primary_archive or "").strip() != effective_archive.strip()
    if primary_differs and not trust_archive:
        warnings.append(
            "Archive hook in worktree differs from primary checkout; skipping (trust mismatch)."
        )
        return {
            "archive_status": "skipped_trust_mismatch",
            "archive_sha256": digest,
            "archive_preview": preview,
        }

    if require_trusted_archive and not trust_archive:
        if not is_hook_trusted(repo_root, "archive", effective_archive, trust_store_path=trust_store_path):
            status = (
                "skipped_trust_mismatch"
                if has_any_trusted_hook(repo_root, "archive", trust_store_path=trust_store_path)
                else "skipped_untrusted"
            )
            return {
                "archive_status": status,
                "archive_sha256": digest,
                "archive_preview": preview,
            }

    if mismatch := _worktree_trust_mismatch(repo_root, worktree_dir):
        warnings.append(f"Skipping archive hook: {mismatch}.")
        return {
            "archive_status": "skipped_trust_mismatch",
            "archive_sha256": digest,
            "archive_preview": preview,
        }

    if trust_archive:
        trust_hook(repo_root, "archive", effective_archive, trust_store_path=trust_store_path)

    result = run_hook_script(
        effective_archive,
        repo_root=repo_root,
        worktree_dir=worktree_dir,
        task_id=task_id,
        hook_kind="archive",
        timeout=hook_timeout,
    )
    return {
        "archive_status": result["status"],
        "archive_sha256": digest,
        "archive_preview": preview,
        "archive_result": result,
    }


# ---------------------------------------------------------------------------
# Worktree Lifecycle APIs
# ---------------------------------------------------------------------------


def _sanitize_task_id(task_id: str) -> str:
    if not isinstance(task_id, str):
        return ""
    return re.sub(r"[^a-zA-Z0-9_\-]", "_", task_id.strip())


def create_worktree(
    task_id: str,
    base_branch: str = "main",
    repo_path: str = ".",
    setup_policy: str = "skip",
    trust_setup: bool = False,
    *,
    trust_store_path: str | Path | None = None,
    hook_timeout: float = DEFAULT_HOOK_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Create `.orch-worktrees/<task_id>` with shared dirs, `.worktreeinclude`, and optional setup hook."""
    clean_task_id = _sanitize_task_id(task_id)
    if not clean_task_id:
        return {"status": "error", "error": "Invalid or empty task_id provided."}

    if not _is_safe_git_ref(base_branch):
        return {
            "status": "error",
            "error": f"Invalid base_branch {base_branch!r}: must be a safe git ref not starting with '-'.",
        }

    if setup_policy not in ("skip", "if_trusted", "run"):
        return {
            "status": "error",
            "error": f"Invalid setup_policy {setup_policy!r}; expected 'skip', 'if_trusted', or 'run'.",
        }

    repo_root, repo_err = resolve_primary_repo_root(repo_path)
    if repo_root is None:
        return {"status": "error", "error": repo_err or "Invalid git repository."}

    try:
        config = load_repo_config(repo_root)
    except RepoConfigError as exc:
        return {"status": "error", "error": f"Invalid {CONFIG_FILENAME}: {exc}"}

    worktrees_base, base_err = _resolve_worktrees_base(repo_root)
    if worktrees_base is None:
        return {"status": "error", "error": base_err or "Invalid worktrees directory."}

    worktree_dir = worktrees_base / clean_task_id
    branch_name = f"orch/{clean_task_id}"

    try:
        if not os.path.lexists(worktrees_base):
            os.mkdir(worktrees_base)
        worktrees_base, base_err = _resolve_worktrees_base(repo_root)
        if worktrees_base is None:
            return {"status": "error", "error": base_err or "Invalid worktrees directory."}

        if os.path.lexists(worktree_dir):
            wt_st = os.lstat(worktree_dir)
            if stat.S_ISLNK(wt_st.st_mode):
                return {
                    "status": "error",
                    "error": f"Refusing to reuse symlink worktree path: {worktree_dir}",
                }
            if not stat.S_ISDIR(wt_st.st_mode):
                return {
                    "status": "error",
                    "error": f"Worktree path exists and is not a directory: {worktree_dir}",
                }
            if Path(os.path.realpath(worktree_dir)) != worktree_dir:
                return {
                    "status": "error",
                    "error": f"Refusing to reuse worktree outside {worktrees_base}: {worktree_dir}",
                }
            return {
                "status": "success",
                "message": "Worktree directory already exists, reusing it.",
                "worktree_path": str(worktree_dir),
                "branch": branch_name,
                "task_id": clean_task_id,
                "reused": True,
                "shared_directories": [],
                "included_paths": [],
                "setup_status": "skipped_reused",
                "warnings": list(config["warnings"]),
            }

        branch_check = _run_git(["rev-parse", "--verify", f"refs/heads/{branch_name}"], repo_root)
        if branch_check.returncode == 0:
            cmd = ["worktree", "add", "--", str(worktree_dir), branch_name]
        else:
            base_check = _run_git(["rev-parse", "--verify", base_branch], repo_root)
            target_base = base_branch if base_check.returncode == 0 else "HEAD"
            cmd = ["worktree", "add", "-b", branch_name, "--", str(worktree_dir), target_base]

        add_res = _run_git(cmd, repo_root)
        if add_res.returncode != 0:
            return {
                "status": "error",
                "error": f"Failed to add git worktree: {add_res.stderr.strip() or add_res.stdout.strip()}",
            }

        warnings: list[str] = list(config["warnings"])

        # Order: shared_directories FIRST, .worktreeinclude SECOND, setup hook THIRD.
        shared_res = apply_shared_directories(
            repo_root, worktree_dir, config["worktree"]["shared_directories"]
        )
        warnings.extend(shared_res["warnings"])

        raw_mb = config["worktree"]["include_copy_budget_mb"]
        safe_mb = min(max(0.0, float(raw_mb)), float(MAX_COPY_BUDGET_MB)) if math.isfinite(raw_mb) else 2048.0
        safe_entries = min(max(0, int(config["worktree"]["include_max_entries"])), MAX_COPY_MAX_ENTRIES)
        budget = WorktreeCopyBudget(
            max_bytes=int(safe_mb * 1024 * 1024),
            max_entries=safe_entries,
        )
        include_res = apply_worktreeinclude(repo_root, worktree_dir, budget=budget)
        warnings.extend(include_res["warnings"])

        setup_info = _evaluate_and_run_setup_hook(
            repo_root=repo_root,
            worktree_dir=worktree_dir,
            task_id=clean_task_id,
            primary_setup=config["scripts"]["setup"],
            setup_policy=setup_policy,
            trust_setup=trust_setup,
            trust_store_path=trust_store_path,
            hook_timeout=hook_timeout,
            warnings=warnings,
        )

        return {
            "status": "success",
            "worktree_path": str(worktree_dir.resolve()),
            "branch": branch_name,
            "task_id": clean_task_id,
            "reused": False,
            "shared_directories": shared_res["linked"],
            "included_paths": include_res["copied"],
            "copy_budget": include_res["budget"],
            "setup_status": setup_info["setup_status"],
            "setup_sha256": setup_info.get("setup_sha256"),
            "setup_preview": setup_info.get("setup_preview"),
            "setup_result": setup_info.get("setup_result"),
            "warnings": warnings,
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def cleanup_worktree(
    task_id: str,
    repo_path: str = ".",
    run_archive: bool = False,
    delete_branch: bool = True,
    force: bool = True,
    *,
    trust_archive: bool = False,
    require_trusted_archive: bool = True,
    trust_store_path: str | Path | None = None,
    hook_timeout: float = DEFAULT_HOOK_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Safely clean up `.orch-worktrees/<task_id>`, unlinking shared dir symlinks first."""
    clean_task_id = _sanitize_task_id(task_id)
    if not clean_task_id:
        return {"status": "error", "error": "Invalid or empty task_id."}

    repo_root, repo_err = resolve_primary_repo_root(repo_path)
    if repo_root is None:
        return {"status": "error", "error": repo_err or "Invalid git repository."}

    worktrees_base, base_err = _resolve_worktrees_base(repo_root)
    if worktrees_base is None:
        return {"status": "error", "error": base_err or "Invalid worktrees directory."}

    worktree_dir = worktrees_base / clean_task_id
    branch_name = f"orch/{clean_task_id}"
    warnings: list[str] = []

    if os.path.islink(worktree_dir):
        return {
            "status": "error",
            "error": f"Refusing to clean symlink worktree path: {worktree_dir}",
        }

    try:
        config = load_repo_config(repo_root)
    except RepoConfigError as exc:
        warnings.append(f"Ignoring invalid {CONFIG_FILENAME} during cleanup: {exc}")
        config = _default_repo_config()

    unlinked_shared: list[str] = []
    archive_info: dict[str, Any] = {"archive_status": "none"}

    try:
        if os.path.lexists(worktree_dir):
            real_wt = Path(os.path.realpath(worktree_dir))
            if (
                real_wt.parent != worktrees_base
                or not real_wt.is_relative_to(worktrees_base)
                or real_wt == worktrees_base
                or real_wt == repo_root
            ):
                return {
                    "status": "error",
                    "error": f"Refusing to clean worktree outside {worktrees_base}: {real_wt}",
                }

            archive_info = _evaluate_and_run_archive_hook(
                repo_root=repo_root,
                worktree_dir=worktree_dir,
                task_id=clean_task_id,
                primary_archive=config["scripts"]["archive"],
                run_archive=run_archive,
                trust_archive=trust_archive,
                require_trusted_archive=require_trusted_archive,
                trust_store_path=trust_store_path,
                hook_timeout=hook_timeout,
                warnings=warnings,
            )

            unlinked_shared, unlink_warnings = unlink_shared_directories(
                worktree_dir, config["worktree"]["shared_directories"]
            )
            warnings.extend(unlink_warnings)

        # Re-verify containment & non-symlink right before destructive commands
        if os.path.islink(worktrees_base) or os.path.islink(worktree_dir):
            return {
                "status": "error",
                "error": f"Refusing to remove symlink worktree path: {worktree_dir}",
            }

        remove_args = ["worktree", "remove"]
        if force:
            remove_args.append("--force")
        remove_args.extend(["--", str(worktree_dir)])
        _run_git(remove_args, repo_root)
        _run_git(["worktree", "prune"], repo_root)

        if os.path.islink(worktree_dir):
            return {
                "status": "error",
                "error": f"Refusing to delete symlink worktree path: {worktree_dir}",
            }
        if worktree_dir.exists() and force:
            real_wt = Path(os.path.realpath(worktree_dir))
            if (
                real_wt.parent == worktrees_base
                and real_wt.is_relative_to(worktrees_base)
                and real_wt != worktrees_base
                and real_wt != repo_root
            ):
                shutil.rmtree(worktree_dir, ignore_errors=True)
            else:
                warnings.append(f"Refused rmtree outside {worktrees_base}: {real_wt}")

        branch_deleted = False
        if delete_branch and _is_safe_git_ref(branch_name):
            del_flag = "-D" if force else "-d"
            br_res = _run_git(["branch", del_flag, "--", branch_name], repo_root)
            branch_deleted = br_res.returncode == 0

        return {
            "status": "success",
            "task_id": clean_task_id,
            "cleaned": not os.path.lexists(worktree_dir),
            "path": str(worktree_dir),
            "branch": branch_name,
            "branch_deleted": branch_deleted,
            "unlinked_shared_directories": unlinked_shared,
            "archive_status": archive_info.get("archive_status", "none"),
            "archive_sha256": archive_info.get("archive_sha256"),
            "archive_preview": archive_info.get("archive_preview"),
            "archive_result": archive_info.get("archive_result"),
            "warnings": warnings,
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def parse_git_worktree_porcelain(repo_root: Path) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` into structured records."""
    res = _run_git(["worktree", "list", "--porcelain"], repo_root)
    if res.returncode != 0:
        return []

    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def _flush() -> None:
        if "worktree" in current:
            current["canonical_path"] = str(Path(os.path.realpath(current["worktree"])))
            current["is_primary"] = len(records) == 0
            records.append(current.copy())

    for line in res.stdout.splitlines():
        if not line.strip():
            _flush()
            current = {}
            continue
        if line.startswith("worktree "):
            if "worktree" in current:
                _flush()
                current = {}
            current["worktree"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
        elif line.startswith("locked"):
            current["locked"] = True
        elif line.startswith("prunable"):
            current["prunable"] = True
    _flush()
    return records


def measure_worktree_disk_bytes(
    worktree_dir: Path,
    *,
    max_walk: int = LIST_WORKTREE_WALK_LIMIT,
) -> tuple[int, int, bool]:
    """Measure allocated disk usage (`st_blocks * 512`), deduplicating hardlinks and skipping symlinks & `.pnpm`."""
    if not worktree_dir.exists() or os.path.islink(worktree_dir):
        return 0, 0, False

    seen_inodes: set[tuple[int, int]] = set()
    total_bytes = 0
    walked = 0
    truncated = False
    stack: list[Path] = [worktree_dir]

    while stack:
        cur_dir = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    if entry.name == ".pnpm":
                        continue
                    walked += 1
                    if walked > max_walk:
                        truncated = True
                        return total_bytes, walked - 1, truncated
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        inode_key = (st.st_dev, st.st_ino)
                        if inode_key in seen_inodes:
                            continue
                        seen_inodes.add(inode_key)
                        blocks = getattr(st, "st_blocks", None)
                        if blocks is not None:
                            total_bytes += int(blocks) * 512
                        else:
                            total_bytes += int(st.st_size)
        except OSError:
            continue

    return total_bytes, walked, truncated


def get_valid_shared_directory_symlinks(worktree_dir: str | Path) -> set[str]:
    """Return normalized relative paths in a linked worktree that are valid configured shared_directories symlinks.

    Only returns a path when:
    - `worktree_dir` is a linked worktree (distinct from primary checkout `repo_root`).
    - The path is declared in primary checkout `.agent-company.json` `worktree.shared_directories`.
    - The path is gitignored in primary checkout `repo_root`.
    - Inside the worktree, the entry is actually a symlink (not a real file/dir) pointing
      specifically to the real directory `repo_root/<rel>`.
    """
    target = Path(worktree_dir).resolve()
    if not target.exists() or os.path.islink(target):
        return set()

    top_res = _run_git(["rev-parse", "--show-toplevel"], target)
    if top_res.returncode != 0 or not top_res.stdout.strip():
        return set()
    wt_root = Path(os.path.realpath(top_res.stdout.strip()))

    repo_root, _err = resolve_primary_repo_root(wt_root)
    if repo_root is None or wt_root == repo_root:
        return set()

    try:
        config = load_repo_config(repo_root)
    except RepoConfigError:
        return set()

    shared_dirs = config["worktree"]["shared_directories"]
    if not shared_dirs:
        return set()

    candidate_targets: list[tuple[str, Path]] = []
    for raw in shared_dirs[:MAX_SHARED_DIRECTORIES]:
        rel = normalize_relative_path(raw)
        if not is_safe_relative_path(rel):
            continue
        ok_parents, _ = _validate_intermediate_parents_within(wt_root, rel, wt_root)
        if not ok_parents:
            continue
        dst = wt_root / rel
        try:
            dst_st = os.lstat(dst)
        except OSError:
            continue
        if not stat.S_ISLNK(dst_st.st_mode):
            continue
        expected_src, _src_err = _validate_source_within_repo(
            repo_root, rel, allow_top_level_symlink=False
        )
        if expected_src is None:
            continue
        try:
            src_st = os.lstat(repo_root / rel)
        except OSError:
            continue
        if not stat.S_ISDIR(src_st.st_mode):
            continue
        if Path(os.path.realpath(dst)) != expected_src:
            continue
        candidate_targets.append((rel, expected_src))

    if not candidate_targets:
        return set()

    ignored_set = filter_gitignored_paths(repo_root, [rel for rel, _ in candidate_targets])
    return {rel for rel, _ in candidate_targets if rel in ignored_set}


def _has_existing_gitdir(worktree_dir: Path) -> bool:
    """Return True if `worktree_dir/.git` is a real git directory or points to an existing gitdir."""
    dot_git = worktree_dir / ".git"
    try:
        st = os.lstat(dot_git)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    if stat.S_ISDIR(st.st_mode):
        return True
    if stat.S_ISREG(st.st_mode):
        try:
            first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            return False
        if not first_line.lower().startswith("gitdir:"):
            return False
        raw_dir = first_line.split(":", 1)[1].strip()
        if not raw_dir:
            return False
        gitdir_path = Path(raw_dir)
        if not gitdir_path.is_absolute():
            gitdir_path = (worktree_dir / gitdir_path).resolve()
        return gitdir_path.is_dir()
    return False


def _is_worktree_dirty(worktree_dir: Path) -> bool:
    """Return True if `worktree_dir` is a valid git worktree with uncommitted/untracked changes.

    Fails closed (returns True) if `worktree_dir` has an existing gitdir and `git status`
    fails or times out (e.g., locked/corrupt index). Untracked (`??`) entries that are verified
    symlinks matching configured `shared_directories` pointing to `repo_root/<rel>` are ignored.
    """
    if not worktree_dir.exists() or os.path.islink(worktree_dir):
        return False
    if not _has_existing_gitdir(worktree_dir):
        return False
    try:
        return _worktree_has_changes(worktree_dir, untracked_files="all")
    except (OSError, subprocess.SubprocessError):
        return True


def _worktree_has_changes(worktree_dir: Path, *, untracked_files: str) -> bool:
    res = _run_git(
        ["status", "--porcelain", "-z", f"--untracked-files={untracked_files}"],
        worktree_dir,
        text=False,
    )
    res.check_returncode()
    entries = res.stdout.split(b"\0")[:-1]
    if any(not entry.startswith(b"?? ") for entry in entries):
        return True
    if not entries:
        return False

    shared_symlinks = get_valid_shared_directory_symlinks(worktree_dir)
    for entry in entries:
        path = os.fsdecode(entry[3:])
        # Git can summarize an untracked parent directory that contains a shared symlink.
        if untracked_files == "normal" and path.endswith("/") and any(
            shared.startswith(path) for shared in shared_symlinks
        ):
            return _worktree_has_changes(worktree_dir, untracked_files="all")
        if path not in shared_symlinks:
            return True
    return False


def _discover_repos(
    repo_path: str | None,
    scan_roots: list[str] | None,
    warnings: list[str],
) -> list[Path]:
    repos: list[Path] = []
    seen: set[Path] = set()

    def _add_repo(candidate: Path, *, is_explicit: bool = False) -> None:
        root, err = resolve_primary_repo_root(candidate)
        if root is not None and root not in seen:
            seen.add(root)
            repos.append(root)
        elif err and is_explicit:
            warnings.append(err)

    if repo_path is not None:
        _add_repo(Path(repo_path).resolve(), is_explicit=True)

    for raw_root in scan_roots or []:
        base = Path(raw_root).expanduser().resolve()
        if not base.exists() or not base.is_dir():
            warnings.append(f"scan_root does not exist or is not a directory: {raw_root}")
            continue
        if os.path.lexists(base / ".git"):
            _add_repo(base)
        try:
            with os.scandir(base) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False) and os.path.lexists(
                        Path(entry.path) / ".git"
                    ):
                        _add_repo(Path(entry.path))
        except OSError as exc:
            warnings.append(f"Cannot scan '{base}': {exc}")

    return repos


def _count_unmerged_commits(
    repo_root: Path,
    worktree_dir: Path,
    branch: str | None,
    warnings: list[str],
    *,
    missing_head: str | None = None,
) -> int:
    try:
        if worktree_dir.is_symlink():
            raise ValueError("checkout is a symlink")
        if worktree_dir.exists():
            if not _has_existing_gitdir(worktree_dir):
                raise ValueError("checkout gitdir is missing or invalid")
            head_ref = _run_git(
                ["rev-parse", "HEAD^{commit}", "--symbolic-full-name", "HEAD"], worktree_dir,
            )
            head_ref.check_returncode()
            head, ref = head_ref.stdout.splitlines()
            if ref != (f"refs/heads/{branch}" if branch else "HEAD"):
                raise ValueError("checkout branch differs from the worktree listing")
        else:
            # Git stores a prunable checkout's HEAD in the common gitdir.
            head = missing_head
        if not head or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head):
            raise ValueError("worktree HEAD is missing or invalid")

        # --branches matches --exclude against short branch names.
        exclude = [f"--exclude={branch}"] if branch else []
        result = _run_git(["rev-list", "--count", head, "--not", *exclude, "--branches", "--tags"], repo_root)
        result.check_returncode()
        return int(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        warnings.append(f"Could not count unmerged commits for {worktree_dir}: {exc}")
    return 1


def _worktree_age_hours(
    repo_root: Path,
    path: Path,
    head: str | None,
    now: float,
    commit_times: dict[str, int | None],
    warnings: list[str],
) -> float | None:
    if head and head not in commit_times:
        commit_times[head] = None
        try:
            result = _run_git(["log", "-1", "--format=%ct", head, "--"], repo_root)
            if result.returncode == 0:
                commit_times[head] = int(result.stdout.strip())
            else:
                warnings.append(f"Could not read HEAD commit time for {path}: {result.stderr.strip()}")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            warnings.append(f"Could not read HEAD commit time for {path}: {exc}")

    timestamps: list[float] = []
    if head and (committed_at := commit_times[head]) is not None:
        timestamps.append(committed_at)
    try:
        timestamps.append(path.lstat().st_mtime)
    except OSError:
        pass
    return round(max(0.0, (now - max(timestamps)) / 3600.0), 3) if timestamps else None


def list_task_worktrees(
    repo_path: str | None = ".",
    scan_roots: list[str] | None = None,
    include_ledger_repos: bool = False,
    *,
    active_worktree_paths: set[str] | None = None,
    max_walk: int = LIST_WORKTREE_WALK_LIMIT,
) -> dict[str, Any]:
    """List task worktrees with orphan, dirty, unmerged commit, age, and disk usage info."""
    _ = include_ledger_repos  # Reserved for Phase 2 Run Ledger integration
    warnings: list[str] = []
    repos = _discover_repos(repo_path, scan_roots, warnings)

    normalized_active: set[str] = set()
    for p in active_worktree_paths or set():
        try:
            normalized_active.add(str(Path(os.path.realpath(p))))
        except OSError:
            normalized_active.add(str(p))

    now = time.time()
    worktrees: list[dict[str, Any]] = []

    for repo_root in repos:
        porcelain = parse_git_worktree_porcelain(repo_root)
        porcelain_by_path: dict[str, dict[str, Any]] = {
            rec["canonical_path"]: rec for rec in porcelain if not rec.get("is_primary")
        }

        wt_base, base_err = _resolve_worktrees_base(repo_root)
        if wt_base is None:
            warnings.append(base_err or f"Refusing to scan invalid worktrees dir in {repo_root}")
            continue
        real_wt_base = wt_base
        seen_names: set[str] = set()
        commit_times: dict[str, int | None] = {}

        # 1. Entries present on disk under .orch-worktrees/*
        if wt_base.exists() and wt_base.is_dir() and not wt_base.is_symlink():
            try:
                entries = sorted(os.scandir(wt_base), key=lambda e: e.name)
            except OSError as exc:
                warnings.append(f"Cannot scan {wt_base}: {exc}")
                entries = []

            # Orphan directories may have only an inferred branch name and no matching ref.
            orphan_refs: set[str] | None = None
            if entries:
                try:
                    refs = _run_git(["for-each-ref", "--format=%(refname)", "refs/heads/orch/"], repo_root)
                    if refs.returncode == 0:
                        orphan_refs = {ref.removeprefix("refs/heads/") for ref in refs.stdout.splitlines()}
                    else:
                        warnings.append(f"Could not list task branches in {repo_root}: {refs.stderr.strip()}")
                except (OSError, subprocess.SubprocessError) as exc:
                    warnings.append(f"Could not list task branches in {repo_root}: {exc}")

            for entry in entries:
                name = entry.name
                if name == RECLAIM_LOCK_FILENAME:
                    continue
                seen_names.add(name)
                wt_path = wt_base / name
                is_sym = os.path.islink(wt_path)
                canonical_wt = str(Path(os.path.realpath(wt_path))) if not is_sym else str(wt_path)
                meta = porcelain_by_path.get(canonical_wt)

                is_registered = meta is not None and not meta.get("prunable", False)
                is_prunable = bool(meta.get("prunable", False)) if meta is not None else False
                exists = wt_path.exists() and not is_sym
                is_orphan = (not is_registered) or is_prunable or is_sym
                is_active = canonical_wt in normalized_active
                is_dirty = _is_worktree_dirty(wt_path) if exists else False

                branch = meta.get("branch") if meta else f"orch/{name}"
                unmerged = 0
                if not is_sym and (
                    meta or orphan_refs is None or branch in orphan_refs or os.path.lexists(wt_path / ".git")
                ):
                    unmerged = _count_unmerged_commits(repo_root, wt_path, branch, warnings)
                age_hours = _worktree_age_hours(
                    repo_root, wt_path, meta.get("head") if meta else None, now, commit_times, warnings,
                )

                disk_bytes, _, truncated = (
                    measure_worktree_disk_bytes(wt_path, max_walk=max_walk)
                    if exists
                    else (0, 0, False)
                )

                worktrees.append(
                    {
                        "task_id": name,
                        "repo_root": str(repo_root),
                        "path": str(wt_path),
                        "branch": branch,
                        "unmerged_commits": unmerged,
                        "registered": is_registered,
                        "prunable": is_prunable,
                        "exists": exists,
                        "is_symlink": is_sym,
                        "orphan": is_orphan,
                        "dirty": is_dirty,
                        "active": is_active,
                        "age_hours": age_hours,
                        "disk_bytes": disk_bytes,
                        "walk_truncated": truncated,
                    }
                )

        # 2. Registered/prunable worktrees under .orch-worktrees/* missing from disk
        for canonical_wt, meta in porcelain_by_path.items():
            wt_p = Path(canonical_wt)
            if wt_p.parent != real_wt_base:
                continue
            name = wt_p.name
            if name in seen_names or name == RECLAIM_LOCK_FILENAME:
                continue
            seen_names.add(name)
            branch = meta.get("branch")
            worktrees.append(
                {
                    "task_id": name,
                    "repo_root": str(repo_root),
                    "path": str(wt_base / name),
                    "branch": branch,
                    "unmerged_commits": _count_unmerged_commits(
                        repo_root, wt_p, branch, warnings, missing_head=meta.get("head"),
                    ),
                    "registered": not meta.get("prunable", False),
                    "prunable": bool(meta.get("prunable", False)),
                    "exists": False,
                    "is_symlink": False,
                    "orphan": True,
                    "dirty": False,
                    "active": canonical_wt in normalized_active,
                    "age_hours": _worktree_age_hours(
                        repo_root, wt_p, meta.get("head"), now, commit_times, warnings,
                    ),
                    "disk_bytes": 0,
                    "walk_truncated": False,
                }
            )

    return {
        "status": "success",
        "worktrees": worktrees,
        "total_count": len(worktrees),
        "orphan_count": sum(1 for w in worktrees if w["orphan"]),
        "dirty_count": sum(1 for w in worktrees if w["dirty"]),
        "total_disk_bytes": sum(int(w["disk_bytes"]) for w in worktrees),
        "repos_scanned": [str(r) for r in repos],
        "warnings": warnings,
    }


def _reclaim_single_worktree_entry(
    repo_root: Path,
    worktrees_base: Path,
    entry: dict[str, Any],
    *,
    shared_directories: list[str],
    delete_branch: bool = True,
) -> tuple[bool, list[str], str | None]:
    """Reclaim one specific worktree entry directly by its exact path without re-sanitizing task_id."""
    wt_path = Path(entry["path"])
    warnings: list[str] = []

    if os.path.islink(worktrees_base) or os.path.islink(wt_path):
        return False, warnings, f"Refused to reclaim symlink worktree: {wt_path}"

    if Path(os.path.realpath(wt_path.parent)) != worktrees_base:
        return False, warnings, f"Refused to reclaim path outside {worktrees_base}: {wt_path}"

    real_target = Path(os.path.realpath(wt_path))
    if (
        real_target == repo_root
        or real_target.parent != worktrees_base
        or not real_target.is_relative_to(worktrees_base)
        or real_target == worktrees_base
    ):
        return False, warnings, f"Refused to reclaim unsafe path: {wt_path}"

    try:
        if wt_path.exists() and not os.path.islink(wt_path):
            _, unlink_warnings = unlink_shared_directories(wt_path, shared_directories)
            warnings.extend(unlink_warnings)

        if os.path.islink(worktrees_base) or os.path.islink(wt_path):
            return False, warnings, f"Refused to reclaim symlink worktree: {wt_path}"

        is_git_wt = bool(entry.get("registered") or entry.get("prunable"))
        if is_git_wt:
            # Remove only this registration. A global prune could drop a skipped detached HEAD.
            removed = _run_git(["worktree", "remove", "--force", "--", str(wt_path)], repo_root)
            if removed.returncode != 0:
                return False, warnings, removed.stderr.strip()

        if wt_path.exists() and not os.path.islink(wt_path):
            real_target = Path(os.path.realpath(wt_path))
            if (
                not os.path.islink(worktrees_base)
                and real_target != repo_root
                and real_target.parent == worktrees_base
                and real_target.is_relative_to(worktrees_base)
                and real_target != worktrees_base
            ):
                shutil.rmtree(wt_path, ignore_errors=True)
            else:
                return False, warnings, f"Refused rmtree outside {worktrees_base}: {real_target}"

        if delete_branch and is_git_wt:
            branch_name = entry.get("branch")
            if isinstance(branch_name, str) and _is_safe_git_ref(branch_name.strip()):
                _run_git(["branch", "-D", "--", branch_name.strip()], repo_root)

        cleaned = not os.path.lexists(wt_path)
        return cleaned, warnings, (None if cleaned else f"Directory still exists after reclaim: {wt_path}")
    except Exception as exc:
        return False, warnings, str(exc)


@contextmanager
def _reclaim_lock(worktrees_base: Path) -> Iterator[None]:
    worktrees_base.mkdir(exist_ok=True)
    base_fd = os.open(worktrees_base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        lock_fd = os.open(
            RECLAIM_LOCK_FILENAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=base_fd,
        )
    finally:
        os.close(base_fd)
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ValueError("reclaim lock is not a regular file")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock_fd)


def reclaim_task_worktrees(
    repo_path: str = ".",
    max_age_hours: float = 24.0,
    dry_run: bool = True,
    include_dirty: bool = False,
    task_ids: list[str] | None = None,
    *,
    active_worktree_paths: set[str] | None = None,
    delete_branch: bool = True,
    include_unmerged: bool = False,
) -> dict[str, Any]:
    """Reclaim stale or orphaned task worktrees, skipping dirty and unmerged ones by default."""
    repo_root, repo_err = resolve_primary_repo_root(repo_path)
    if repo_root is None:
        return {"status": "error", "error": repo_err or "Invalid git repository."}

    threshold_hours = max(0.0, float(max_age_hours))
    worktrees_base, base_err = _resolve_worktrees_base(repo_root)
    if worktrees_base is None:
        return {"status": "error", "error": base_err or "Invalid worktrees directory."}

    try:
        with nullcontext() if dry_run else _reclaim_lock(worktrees_base):
            return _reclaim_task_worktrees(
                repo_root, worktrees_base, threshold_hours,
                dry_run=dry_run, include_dirty=include_dirty, task_ids=task_ids,
                active_worktree_paths=active_worktree_paths, delete_branch=delete_branch,
                include_unmerged=include_unmerged,
            )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"status": "error", "error": f"Could not reclaim worktrees in {worktrees_base}: {exc}"}


def _reclaim_task_worktrees(
    repo_root: Path,
    worktrees_base: Path,
    threshold_hours: float,
    *,
    dry_run: bool,
    include_dirty: bool,
    task_ids: list[str] | None,
    active_worktree_paths: set[str] | None,
    delete_branch: bool,
    include_unmerged: bool,
) -> dict[str, Any]:
    listing = list_task_worktrees(
        repo_path=str(repo_root),
        active_worktree_paths=active_worktree_paths,
    )
    if listing.get("status") != "success":
        return listing

    wanted_ids: set[str] | None = set(task_ids) if task_ids is not None else None

    candidates: list[dict[str, Any]] = []
    reclaimed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = list(listing.get("warnings", []))

    for entry in listing["worktrees"]:
        tid = entry["task_id"]
        if wanted_ids is not None and tid not in wanted_ids:
            continue

        wt_path = Path(entry["path"])
        if entry.get("is_symlink") or os.path.islink(wt_path):
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "symlink_worktree"})
            continue

        real_target = Path(os.path.realpath(wt_path))
        if real_target == repo_root:
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "primary_checkout"})
            continue

        if not real_target.is_relative_to(worktrees_base) or real_target == worktrees_base:
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "outside_worktrees_dir"})
            continue

        if entry["active"]:
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "active"})
            continue

        if entry["unmerged_commits"] and not include_unmerged:
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "unmerged_commits"})
            continue

        if entry["dirty"] and not include_dirty:
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "dirty"})
            continue

        age = entry.get("age_hours")
        if age is not None and age < threshold_hours:
            skipped.append({"task_id": tid, "path": entry["path"], "reason": "too_recent"})
            continue

        candidates.append(entry)

    would_reclaim_bytes = sum(int(c["disk_bytes"]) for c in candidates)
    reclaimed_bytes = 0

    if not dry_run:
        try:
            config = load_repo_config(repo_root)
            shared_dirs = config["worktree"]["shared_directories"]
        except RepoConfigError as exc:
            warnings.append(f"Ignoring invalid {CONFIG_FILENAME} during reclaim: {exc}")
            shared_dirs = []

        for entry in candidates:
            wt_path = Path(entry["path"])
            dirty = _is_worktree_dirty(wt_path)
            reason = None
            is_git_wt = entry["registered"] or entry["prunable"]
            if is_git_wt or entry["unmerged_commits"] or os.path.lexists(wt_path / ".git"):
                missing_head = None
                if is_git_wt and not wt_path.exists():
                    missing_head = next(
                        (
                            meta.get("head") for meta in parse_git_worktree_porcelain(repo_root)
                            if meta["canonical_path"] == entry["path"] and meta.get("branch") == entry["branch"]
                        ),
                        None,
                    )
                unmerged = _count_unmerged_commits(
                    repo_root, wt_path, entry["branch"], warnings, missing_head=missing_head,
                )
                if unmerged and not include_unmerged:
                    reason = "unmerged_commits"
            if reason is None and dirty and not include_dirty:
                reason = "dirty"
            if reason:
                skipped.append({"task_id": entry["task_id"], "path": entry["path"], "reason": reason})
                continue
            cleaned, entry_warnings, err = _reclaim_single_worktree_entry(
                repo_root,
                worktrees_base,
                entry,
                shared_directories=shared_dirs,
                delete_branch=delete_branch,
            )
            warnings.extend(entry_warnings)
            if cleaned:
                reclaimed.append(
                    {
                        "task_id": entry["task_id"],
                        "path": entry["path"],
                        "disk_bytes": entry["disk_bytes"],
                        "orphan": entry["orphan"],
                        "dirty": dirty,
                    }
                )
                reclaimed_bytes += int(entry["disk_bytes"])
            else:
                warnings.append(
                    f"Failed to reclaim '{entry['task_id']}': {err or 'unknown error'}"
                )
    return {
        "status": "success",
        "repo_root": str(repo_root),
        "dry_run": dry_run,
        "max_age_hours": threshold_hours,
        "include_dirty": include_dirty,
        "include_unmerged": include_unmerged,
        "candidates": candidates,
        "reclaimed": reclaimed,
        "skipped": skipped,
        "reclaimed_bytes": reclaimed_bytes,
        "would_reclaim_bytes": would_reclaim_bytes,
        "warnings": warnings,
    }
