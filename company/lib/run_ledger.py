"""SQLite WAL Run Ledger, Decision Gates, Needs You queue, and PII/Secret guard.

Pure Python 3.12+ standard library implementation providing:
- Secure SQLite WAL ledger (`runs -> tasks -> attempts -> decision_gates`) with
  `0o700` parent directory, `0o600` DB file permissions, symlink rejection,
  `PRAGMA user_version` schema tracking, and concurrency-safe `BEGIN IMMEDIATE`
  write transactions.
- Mandatory PII & Secret guard (`find_pii_or_secret_violations`,
  `sanitize_error_excerpt`) blocking personal VN phone numbers, Zalo UIDs,
  personal emails, API keys, PEM private keys, Bearer tokens, and secret env
  assignments from entering `decision_gates` and redacting them from
  `attempts.error_excerpt`.
- Clean orchestration APIs for `bin/crew`, `company/tools.py`,
  `company/lib/engine_health.py`, and `company/lib/worktree_ops.py`.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import random
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

CURRENT_SCHEMA_VERSION = 1

LEDGER_DB_ENV = "CREW_LEDGER_DB"
RUNS_DIR_ENV = "CREW_RUNS_DIR"
RUN_ID_ENV = "CREW_RUN_ID"
DEFAULT_RUNS_DIR = Path("~/.cache/company-runs")
DEFAULT_LEDGER_FILENAME = "ledger.sqlite"

SQLITE_BUSY_TIMEOUT_MS = 5_000
SQLITE_CONNECT_TIMEOUT_SEC = 30.0
_WRITE_RETRY_ATTEMPTS = 8
_WRITE_RETRY_BASE_SEC = 0.015

DEFAULT_ERROR_EXCERPT_MAX_LEN = 400
MAX_LIST_LIMIT = 500

VALID_RUN_KINDS = frozenset({"engineering", "marketing", "moretech_ops", "mixed"})
VALID_RUN_STATUSES = frozenset({"active", "waiting_decision", "completed", "failed", "cancelled"})
VALID_TASK_STATUSES = frozenset({"pending", "running", "completed", "failed", "blocked", "needs_you"})
VALID_ATTEMPT_OUTCOMES = frozenset(
    {
        "running",
        "ok",
        "failed",
        "quota_exceeded",
        "account_blocked",
        "timeout",
        "scope_dirty",
        "invalid_manifest",
        "cooldown_skip",
    }
)
VALID_GATE_SOURCES = frozenset(
    {
        "code_diff",
        "worker_failure",
        "worker_decision",
        "postiz_draft",
        "zalo_campaign",
        "setup_hook",
        "other",
    }
)
VALID_GATE_STATUSES = frozenset({"pending", "approved", "rejected", "resolved", "expired"})
VALID_GATE_RESOLUTIONS = frozenset({"approved", "rejected", "resolved", "expired"})

PUBLIC_MORETECH_HOTLINES = frozenset({"0395656909", "84395656909"})

_ALLOWED_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "localhost",
        "invalid",
        "test.local",
    }
)
_NOREPLY_LOCAL_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply")

# --- PII & Secret detection patterns (strictly linear / atomic, ReDoS-safe) ---

_REDACTED_PLACEHOLDER_RE = re.compile(r"\[REDACTED(?::[A-Za-z0-9_-]+)?\]")

_VN_PHONE_RE = re.compile(
    r"(?<!\d)(?:\(\+?84\)[.\-\s]{0,3}|\+?84[.\-\s]{0,3}|0)(?:3|5|7|8|9)(?:(?>[.\-\s]{0,2})\d){8}(?!\d)"
)

_ZALO_UID_FWD_RE = re.compile(
    r"(?i)"
    r"(\b(?:zalo(?:[\s_-]{1,2}(?:uid|id))?|uid|user[\s_-]?id|userId|"
    r"khach(?:[\s_-]{1,2}hang)?|khách(?:[\s_-]{1,2}hàng)?|"
    r"customer(?:[\s_-]?id)?|recipient(?:[\s_-]?id)?|"
    r"owner[\s_-]?uid|to[\s_-]?uid|globalId|id)"
    r"(?>[\"']?[ \t]{0,4}[:=\-#]?[ \t]{0,4}[\"'\(\[]?[ \t]{0,4}))"
    r"(\d{15,20})(?!\d)"
)

_ZALO_UID_REV_RE = re.compile(
    r"(?i)(?<!\d)(\d{15,20})"
    r"((?>[ \t]{0,4}[\(\[]?[ \t]{0,4})(?:zalo|uid|user[\s_-]?id|khach|khách|customer|recipient)\b)"
)

_ZALO_UID_JSON_RE = re.compile(
    r"(?i)([\"'](?:uid|userId|user_id|zalo_uid|zaloId|customer_id|recipient_id|globalId)[\"']"
    r"(?>[ \t]{0,4}:[ \t]{0,4}[\"']?))(\d{15,20})([\"']?)"
)

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+))(?![A-Za-z0-9._%+-])"
)

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]{0,65536}?"
    r"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|$)"
)
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")

_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key_sk",
        re.compile(r"(?:sk-(?:proj|ant|live|test)-(?>[A-Za-z0-9_-]{16,})|\bsk-(?>[A-Za-z0-9_-]{16,}))\b"),
    ),
    ("api_key_google", re.compile(r"\bAIza(?>[0-9A-Za-z_-]{30,})\b")),
    ("github_token", re.compile(r"\bgh[pousr]_(?>[A-Za-z0-9]{20,})\b")),
    ("github_pat", re.compile(r"\bgithub_pat_(?>[A-Za-z0-9_]{20,})\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-(?>[A-Za-z0-9-]{10,})\b")),
)

_BEARER_RE = re.compile(
    r"(?i)(\bBearer(?>[ \t]{1,4}))(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[A-Za-z0-9._~+/=-]{16,}))"
)

_SECRET_ASSIGN_RE = re.compile(
    r"(?i)"
    r"((?<![A-Z0-9_-])[A-Z0-9_-]{0,64}(?:API[-_]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE[-_]?KEY)"
    r"[\"']?(?>[ \t]{0,4}[:=][ \t]{0,4}))"
    r"(?:\"((?>[^\"\r\n]{6,}))\"|'((?>[^'\r\n]{6,}))'|(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[^\s\"';,}\])\r\n]{6,})))"
)

_MACOS_SYSTEM_ROOT_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})
_RUNS_DIR_OWNED_NAMES = frozenset(
    {
        "events.jsonl",
        "cooldowns.json",
        "trusted_hooks.json",
        "manifests",
        "logs",
        "memory",
    }
)

# --- Run / Task inference patterns ---

_SPEC_SLUG_RE = re.compile(r"company-runs/([A-Za-z0-9._-]+)/[^/\s)\"']+\.md", re.IGNORECASE)
_TASK_ID_RE = re.compile(
    r"(?:^|[\s(\[])(?:task_id\s*[:=]\s*|Task\s*:?\s+)([A-Za-z0-9][A-Za-z0-9._-]{0,63})\b",
    re.IGNORECASE,
)
_TASK_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "description",
        "details",
        "for",
        "from",
        "in",
        "is",
        "it",
        "list",
        "of",
        "on",
        "or",
        "overview",
        "should",
        "summary",
        "that",
        "the",
        "this",
        "to",
        "was",
        "will",
        "with",
    }
)
_SLUG_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
  run_id        TEXT PRIMARY KEY,
  kind          TEXT NOT NULL CHECK(kind IN ('engineering', 'marketing', 'moretech_ops', 'mixed')),
  repo_path     TEXT,
  title         TEXT NOT NULL,
  spec_path     TEXT,
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'waiting_decision', 'completed', 'failed', 'cancelled')),
  created_at    REAL NOT NULL,
  updated_at    REAL NOT NULL,
  completed_at  REAL
);

CREATE TABLE IF NOT EXISTS tasks (
  run_id         TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  task_id        TEXT NOT NULL,
  role           TEXT NOT NULL,
  title          TEXT NOT NULL,
  worktree_path  TEXT,
  status         TEXT NOT NULL DEFAULT 'pending'
                 CHECK(status IN ('pending', 'running', 'completed', 'failed', 'blocked', 'needs_you')),
  fail_count     INTEGER NOT NULL DEFAULT 0,
  summary        TEXT,
  manifest_path  TEXT,
  created_at     REAL NOT NULL,
  updated_at     REAL NOT NULL,
  completed_at   REAL,
  PRIMARY KEY (run_id, task_id)
);

CREATE TABLE IF NOT EXISTS attempts (
  attempt_id     TEXT PRIMARY KEY,
  run_id         TEXT NOT NULL,
  task_id        TEXT NOT NULL,
  pid            INTEGER,
  cwd            TEXT,
  engine         TEXT NOT NULL,
  model          TEXT NOT NULL,
  effort         TEXT,
  outcome        TEXT NOT NULL
                 CHECK(outcome IN ('running', 'ok', 'failed', 'quota_exceeded', 'account_blocked',
                                   'timeout', 'scope_dirty', 'invalid_manifest', 'cooldown_skip')),
  duration_ms    INTEGER,
  error_excerpt  TEXT,
  started_at     REAL NOT NULL,
  finished_at    REAL,
  FOREIGN KEY (run_id, task_id) REFERENCES tasks(run_id, task_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_attempts_engine_started ON attempts(engine, model, started_at);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_at);

CREATE TABLE IF NOT EXISTS decision_gates (
  gate_id         TEXT PRIMARY KEY,
  run_id          TEXT REFERENCES runs(run_id) ON DELETE SET NULL,
  task_id         TEXT,
  source          TEXT NOT NULL
                  CHECK(source IN ('code_diff', 'worker_failure', 'worker_decision',
                                   'postiz_draft', 'zalo_campaign', 'setup_hook', 'other')),
  repo_or_channel TEXT NOT NULL,
  title           TEXT NOT NULL,
  question        TEXT NOT NULL,
  options_json    TEXT NOT NULL DEFAULT '[]',
  artifact_ref    TEXT,
  status          TEXT NOT NULL DEFAULT 'pending'
                  CHECK(status IN ('pending', 'approved', 'rejected', 'resolved', 'expired')),
  resolution      TEXT,
  resolved_by     TEXT,
  created_at      REAL NOT NULL,
  resolved_at     REAL
);

CREATE INDEX IF NOT EXISTS idx_gates_status ON decision_gates(status, created_at);
"""

_INIT_LOCKS_GUARD = threading.Lock()
_INIT_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _INIT_LOCKS_GUARD:
        lock = _INIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INIT_LOCKS[key] = lock
        return lock


def resolve_ledger_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve the SQLite ledger path by priority: arg -> CREW_LEDGER_DB -> CREW_RUNS_DIR -> default."""
    if db_path is not None:
        raw = str(db_path).strip()
        if raw:
            if "\x00" in raw:
                raise ValueError("db_path must not contain null bytes")
            return Path(raw).expanduser()

    env_db = os.environ.get(LEDGER_DB_ENV, "").strip()
    if env_db:
        if "\x00" in env_db:
            raise ValueError(f"{LEDGER_DB_ENV} must not contain null bytes")
        return Path(env_db).expanduser()

    env_runs = os.environ.get(RUNS_DIR_ENV, "").strip()
    if env_runs:
        if "\x00" in env_runs:
            raise ValueError(f"{RUNS_DIR_ENV} must not contain null bytes")
        return Path(env_runs).expanduser() / DEFAULT_LEDGER_FILENAME

    return DEFAULT_RUNS_DIR.expanduser() / DEFAULT_LEDGER_FILENAME


def _normalize_phone_digits(raw: str) -> str:
    return re.sub(r"\D", "", raw)


def _is_allowed_email(email: str, domain: str) -> bool:
    local, _, _ = email.partition("@")
    local_low = local.lower()
    domain_low = domain.lower()
    if domain_low in _ALLOWED_EMAIL_DOMAINS:
        return True
    if domain_low.endswith((".example.com", ".example.org", ".example.net", ".example", ".invalid")):
        return True
    if any(local_low.startswith(prefix) for prefix in _NOREPLY_LOCAL_PREFIXES):
        return True
    if "noreply" in domain_low.split("."):
        return True
    return False


def _is_redacted_placeholder(value: str) -> bool:
    return bool(_REDACTED_PLACEHOLDER_RE.fullmatch(value.strip()))


def _extract_secret_assign_value(match: re.Match[str]) -> tuple[str, str]:
    """Return `(value, quote_char)` from a `_SECRET_ASSIGN_RE` match."""
    if match.group(2) is not None:
        return match.group(2), '"'
    if match.group(3) is not None:
        return match.group(3), "'"
    return match.group(4) or "", ""


def find_pii_or_secret_violations(
    text: str,
    *,
    allowlisted_phones: frozenset[str] | set[str] | None = None,
) -> list[str]:
    """Return deduplicated violation categories found in `text` (never echoing raw secrets/PII)."""
    if not isinstance(text, str) or not text:
        return []

    allowed_digits = (
        frozenset(_normalize_phone_digits(p) for p in allowlisted_phones)
        if allowlisted_phones
        else frozenset()
    )
    found: list[str] = []

    def _add(code: str) -> None:
        if code not in found:
            found.append(code)

    # 1. Vietnamese personal phone numbers
    for match in _VN_PHONE_RE.finditer(text):
        digits = _normalize_phone_digits(match.group(0))
        if digits not in allowed_digits:
            _add("vn_phone")
            break

    # 2. Zalo customer UIDs (15-20 digits with UID/Zalo/customer context or JSON keys)
    if (
        _ZALO_UID_JSON_RE.search(text)
        or _ZALO_UID_FWD_RE.search(text)
        or _ZALO_UID_REV_RE.search(text)
    ):
        _add("zalo_uid")

    # 3. Personal email addresses (excluding example/noreply)
    for match in _EMAIL_RE.finditer(text):
        if not _is_allowed_email(match.group(1), match.group(2)):
            _add("personal_email")
            break

    # 4. Private keys (PEM)
    if _PEM_HEADER_RE.search(text):
        _add("private_key")

    # 5. API keys & provider tokens
    for code, pattern in _TOKEN_PATTERNS:
        if pattern.search(text):
            _add(code)

    # 6. Bearer tokens
    for match in _BEARER_RE.finditer(text):
        if not _is_redacted_placeholder(match.group(2)):
            _add("bearer_token")
            break

    # 7. Secret environment / config / JSON / header assignments
    for match in _SECRET_ASSIGN_RE.finditer(text):
        val, _ = _extract_secret_assign_value(match)
        if val and not _is_redacted_placeholder(val):
            _add("secret_assignment")
            break

    return found


def sanitize_error_excerpt(text: str | None, max_len: int = DEFAULT_ERROR_EXCERPT_MAX_LEN) -> str:
    """Redact PII/secrets from an error excerpt and bound its length safely."""
    if not text:
        return ""
    if max_len <= 0:
        return ""

    cleaned = str(text).replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")

    # Redact PEM private key blocks first (multi-line)
    cleaned = _PEM_BLOCK_RE.sub("[REDACTED:private_key]", cleaned)

    # Redact provider tokens
    for code, pattern in _TOKEN_PATTERNS:
        cleaned = pattern.sub(f"[REDACTED:{code}]", cleaned)

    # Redact Bearer tokens
    cleaned = _BEARER_RE.sub(
        lambda m: m.group(0)
        if _is_redacted_placeholder(m.group(2))
        else f"{m.group(1)}[REDACTED:bearer_token]",
        cleaned,
    )

    # Redact secret assignments (preserve variable/key name and surrounding quotes)
    def _redact_secret_assign(match: re.Match[str]) -> str:
        val, quote = _extract_secret_assign_value(match)
        if _is_redacted_placeholder(val):
            return match.group(0)
        return f"{match.group(1)}{quote}[REDACTED:secret]{quote}"

    cleaned = _SECRET_ASSIGN_RE.sub(_redact_secret_assign, cleaned)

    # Redact Zalo UIDs in JSON, forward, and reverse contexts
    cleaned = _ZALO_UID_JSON_RE.sub(r"\1[REDACTED:zalo_uid]\3", cleaned)
    cleaned = _ZALO_UID_FWD_RE.sub(r"\1[REDACTED:zalo_uid]", cleaned)
    cleaned = _ZALO_UID_REV_RE.sub(r"[REDACTED:zalo_uid]\2", cleaned)

    # Redact personal emails (preserve example/noreply)
    cleaned = _EMAIL_RE.sub(
        lambda m: m.group(0) if _is_allowed_email(m.group(1), m.group(2)) else "[REDACTED:email]",
        cleaned,
    )

    # Redact Vietnamese personal mobile phone numbers
    cleaned = _VN_PHONE_RE.sub("[REDACTED:vn_phone]", cleaned)

    cleaned = cleaned.strip()
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    return cleaned[: max_len - 3].rstrip() + "..."


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _iter_strings(k)
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


def _check_gate_fields_for_pii(fields: dict[str, Any]) -> None:
    issues: list[str] = []
    for field_name, value in fields.items():
        if value is None:
            continue
        field_violations: list[str] = []
        for text in _iter_strings(value):
            for code in find_pii_or_secret_violations(text):
                if code not in field_violations:
                    field_violations.append(code)
        if field_violations:
            issues.append(f"{field_name}({', '.join(field_violations)})")
    if issues:
        raise ValueError(
            "Decision gate rejected by PII/secret guard: " + "; ".join(issues)
        )


def _sanitize_slug(raw: str, fallback: str = "workspace") -> str:
    cleaned = _SLUG_SANITIZE_RE.sub("-", raw.strip()).strip(".-")
    return cleaned[:80] if cleaned else fallback


def infer_run_and_task(
    brief: str,
    role: str,
    cwd: str,
    slot: str,
    env_run_id: str | None = None,
) -> tuple[str, str]:
    """Infer `(run_id, task_id)` from env/brief/cwd/slot for `bin/crew` ledger tracking."""
    # 1. Infer run_id
    run_id = ""
    if env_run_id is not None:
        candidate = env_run_id.strip()
        if candidate:
            run_id = candidate
    else:
        env_val = os.environ.get(RUN_ID_ENV, "").strip()
        if env_val:
            run_id = env_val

    if not run_id and brief:
        spec_match = _SPEC_SLUG_RE.search(brief)
        if spec_match:
            run_id = _sanitize_slug(spec_match.group(1), fallback="run")

    if not run_id:
        cwd_path = Path(cwd).expanduser() if cwd else Path.cwd()
        # If cwd is a worktree under `.orch-worktrees/<task_id>`, use the parent repo name.
        if cwd_path.parent.name == ".orch-worktrees" and cwd_path.parent.parent.name:
            repo_name = cwd_path.parent.parent.name
        else:
            repo_name = cwd_path.name or "workspace"
        run_id = f"repo:{_sanitize_slug(repo_name, fallback='workspace')}"

    # 2. Infer task_id
    task_id = ""
    if brief:
        for match in _TASK_ID_RE.finditer(brief):
            candidate = match.group(1).strip(".,;:")
            if candidate and candidate.lower() not in _TASK_STOPWORDS:
                task_id = candidate
                break

    if not task_id:
        task_id = (slot or "").strip() or (role or "").strip() or "task"

    return run_id, task_id


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"{label} must not be a symlink: {path}")


def _check_no_symlink_ancestors(db_path: Path) -> None:
    """Reject any symlink component along `db_path.parent` (allowing macOS /var, /tmp, /etc roots)."""
    abs_db = Path(os.path.abspath(str(db_path)))
    cur = Path(abs_db.anchor)
    for part in abs_db.parent.parts[1:]:
        cur = cur / part
        if sys.platform == "darwin" and str(cur) in _MACOS_SYSTEM_ROOT_SYMLINKS:
            continue
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Ledger path traverses symlink ancestor: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Ledger ancestor is not a directory: {cur}")


def _is_dedicated_ledger_dir(parent: Path, db_filename: str) -> bool:
    """Return True if `parent` is a dedicated runs/ledger directory safe to chmod 0o700."""
    try:
        real_parent = Path(os.path.realpath(parent))
    except OSError:
        return False

    protected_roots = {
        Path("/"),
        Path(os.path.realpath(os.path.expanduser("~"))),
        Path(os.path.realpath(os.getcwd())),
        Path(os.path.realpath("/tmp")),
    }
    if real_parent in protected_roots:
        return False
    if os.path.lexists(real_parent / ".git"):
        return False
    if real_parent.name == DEFAULT_RUNS_DIR.name:
        return True

    allowed_names = set(_RUNS_DIR_OWNED_NAMES) | {
        db_filename,
        f"{db_filename}-wal",
        f"{db_filename}-shm",
        f"{db_filename}-journal",
    }
    try:
        with os.scandir(real_parent) as it:
            for entry in it:
                if entry.name not in allowed_names:
                    return False
    except OSError:
        return False
    return True


def _ensure_secure_storage(db_path: Path) -> None:
    """Ensure no symlink ancestors/targets, created/dedicated dirs are 0o700, and DB file is 0o600."""
    _check_no_symlink_ancestors(db_path)
    parent = db_path.parent
    _reject_symlink(parent, "Ledger directory")
    _reject_symlink(db_path, "Ledger DB path")

    # Reject pre-planted WAL/SHM symlinks before SQLite touches them
    _reject_symlink(Path(f"{db_path}-wal"), "Ledger WAL sidecar")
    _reject_symlink(Path(f"{db_path}-shm"), "Ledger SHM sidecar")

    abs_parent = Path(os.path.abspath(str(parent)))
    to_create: list[Path] = []
    probe = abs_parent
    while not os.path.lexists(probe) and probe != probe.parent:
        to_create.append(probe)
        probe = probe.parent
    to_create.reverse()

    for new_dir in to_create:
        try:
            os.mkdir(new_dir, 0o700)
        except FileExistsError:
            pass
        st_new = os.lstat(new_dir)
        if stat.S_ISLNK(st_new.st_mode) or not stat.S_ISDIR(st_new.st_mode):
            raise ValueError(f"Ledger parent must be a real directory: {new_dir}")
        os.chmod(new_dir, 0o700)

    st_parent = os.lstat(abs_parent)
    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise ValueError(f"Ledger parent must be a real directory: {abs_parent}")

    # Only tighten pre-existing directory permissions when it is a dedicated ledger/runs directory
    if not to_create and _is_dedicated_ledger_dir(abs_parent, db_path.name):
        if stat.S_IMODE(st_parent.st_mode) != 0o700:
            try:
                os.chmod(abs_parent, 0o700)
            except PermissionError as exc:
                raise PermissionError(
                    f"Unable to set 0o700 on ledger directory {abs_parent}: {exc}"
                ) from exc

    # Atomically create/open the DB file with O_NOFOLLOW and enforce 0o600 before sqlite3 opens it.
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(db_path), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Ledger DB path must not be a symlink: {db_path}") from exc
        if exc.errno == errno.EISDIR:
            raise ValueError(f"Ledger DB path must be a regular file, not a directory: {db_path}") from exc
        raise
    try:
        st_file = os.fstat(fd)
        if not stat.S_ISREG(st_file.st_mode):
            raise ValueError(f"Ledger DB path must be a regular file: {db_path}")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _validate_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive integer, got {limit!r}")
    return min(limit, MAX_LIST_LIMIT)


def _validate_finite_hours(hours: Any, *, name: str, allow_zero: bool = False) -> float:
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {hours!r}")
    val = float(hours)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {hours!r}")
    if allow_zero:
        if val < 0.0:
            raise ValueError(f"{name} must be >= 0, got {hours!r}")
    else:
        if val <= 0.0:
            raise ValueError(f"{name} must be > 0, got {hours!r}")
    return val


def _harden_sidecar_permissions(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        if stat.S_IMODE(st.st_mode) != 0o600:
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass


def _canonical_path_str(path: str | Path | None) -> str | None:
    if path is None:
        return None
    raw = str(path).strip()
    if not raw:
        return None
    expanded = os.path.expanduser(raw)
    if os.path.exists(expanded):
        return os.path.realpath(expanded)
    return os.path.abspath(expanded)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _hydrate_gate_row(row: sqlite3.Row, *, now: float | None = None) -> dict[str, Any]:
    item = _row_to_dict(row)
    try:
        options = json.loads(item.get("options_json") or "[]")
        if not isinstance(options, list):
            options = [options]
    except ValueError:
        options = []
    item["options"] = options
    if now is not None and item.get("created_at") is not None:
        item["age_sec"] = max(0.0, round(now - float(item["created_at"]), 1))
    return item


class RunLedger:
    """Concurrency-safe SQLite WAL Run Ledger for multi-repo and MORETECH orchestration."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = resolve_ledger_db_path(db_path)
        self._initialize_db()

    def __enter__(self) -> RunLedger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """No-op close hook (connections are short-lived and deterministically closed per call)."""

    def _open_connection(self) -> sqlite3.Connection:
        _check_no_symlink_ancestors(self.db_path)
        _reject_symlink(self.db_path, "Ledger DB path")
        _reject_symlink(Path(f"{self.db_path}-wal"), "Ledger WAL sidecar")
        _reject_symlink(Path(f"{self.db_path}-shm"), "Ledger SHM sidecar")
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=SQLITE_CONNECT_TIMEOUT_SEC,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        except Exception:
            conn.close()
            raise
        return conn

    def _initialize_db(self) -> None:
        with _get_path_lock(self.db_path):
            _ensure_secure_storage(self.db_path)
            for attempt in range(_WRITE_RETRY_ATTEMPTS):
                conn = self._open_connection()
                try:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
                    if version > CURRENT_SCHEMA_VERSION:
                        raise ValueError(
                            f"Ledger DB schema version {version} is newer than supported "
                            f"version {CURRENT_SCHEMA_VERSION}"
                        )
                    if version < CURRENT_SCHEMA_VERSION:
                        conn.execute("BEGIN IMMEDIATE;")
                        try:
                            # Re-check version inside write lock to avoid redundant DDL
                            version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
                            if version < CURRENT_SCHEMA_VERSION:
                                for stmt in _SCHEMA_SQL.split(";"):
                                    sql = stmt.strip()
                                    if sql:
                                        conn.execute(sql)
                                conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION};")
                            conn.execute("COMMIT;")
                        except Exception:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("ROLLBACK;")
                            raise
                    _harden_sidecar_permissions(self.db_path)
                    return
                except sqlite3.OperationalError as exc:
                    if not _is_busy_error(exc) or attempt + 1 >= _WRITE_RETRY_ATTEMPTS:
                        raise
                    time.sleep(_WRITE_RETRY_BASE_SEC * (2**attempt) * random.uniform(0.5, 1.5))
                finally:
                    conn.close()

    def _run_write(self, fn: Any) -> Any:
        for attempt in range(_WRITE_RETRY_ATTEMPTS):
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    result = fn(conn)
                    conn.execute("COMMIT;")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK;")
                    raise
                _harden_sidecar_permissions(self.db_path)
                return result
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc) or attempt + 1 >= _WRITE_RETRY_ATTEMPTS:
                    raise
                time.sleep(_WRITE_RETRY_BASE_SEC * (2**attempt) * random.uniform(0.5, 1.5))
            finally:
                conn.close()

    def _run_read(self, fn: Any) -> Any:
        for attempt in range(_WRITE_RETRY_ATTEMPTS):
            conn = self._open_connection()
            try:
                return fn(conn)
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc) or attempt + 1 >= _WRITE_RETRY_ATTEMPTS:
                    raise
                time.sleep(_WRITE_RETRY_BASE_SEC * (2**attempt) * random.uniform(0.5, 1.5))
            finally:
                conn.close()

    # --- Internal helpers (executed inside an active write transaction) ---

    def _ensure_run_in_tx(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        *,
        kind: str = "engineering",
        repo_path: str | None = None,
        title: str = "",
        spec_path: str | None = None,
        status: str = "active",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        existing = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if existing is None:
            completed_at = ts if status in ("completed", "failed", "cancelled") else None
            eff_title = title.strip() or run_id
            conn.execute(
                """
                INSERT INTO runs (run_id, kind, repo_path, title, spec_path, status, created_at, updated_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, kind, repo_path, eff_title, spec_path, status, ts, ts, completed_at),
            )
        else:
            new_repo = repo_path if repo_path else existing["repo_path"]
            new_spec = spec_path if spec_path else existing["spec_path"]
            new_title = title.strip() if title.strip() else existing["title"]
            new_kind = kind if kind != "engineering" or existing["kind"] == "engineering" else existing["kind"]

            # Preserve waiting_decision when ensure_run is called with default status='active'
            if existing["status"] == "waiting_decision" and status == "active":
                pending_gates = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM decision_gates WHERE run_id = ? AND status = 'pending'",
                        (run_id,),
                    ).fetchone()[0]
                )
                new_status = "waiting_decision" if pending_gates > 0 else "active"
            else:
                new_status = status

            if new_status in ("completed", "failed", "cancelled"):
                completed_at = existing["completed_at"] if existing["completed_at"] is not None else ts
            else:
                completed_at = None

            conn.execute(
                """
                UPDATE runs
                SET kind = ?, repo_path = ?, title = ?, spec_path = ?, status = ?, updated_at = ?, completed_at = ?
                WHERE run_id = ?
                """,
                (new_kind, new_repo, new_title, new_spec, new_status, ts, completed_at, run_id),
            )
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return _row_to_dict(row)

    def _recompute_run_status_in_tx(self, conn: sqlite3.Connection, run_id: str, now: float) -> str | None:
        run_row = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run_row is None:
            return None
        current_status = str(run_row["status"])
        if current_status == "cancelled":
            conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
            return current_status

        pending_gates = int(
            conn.execute(
                "SELECT COUNT(*) FROM decision_gates WHERE run_id = ? AND status = 'pending'",
                (run_id,),
            ).fetchone()[0]
        )
        task_statuses = [
            str(r["status"])
            for r in conn.execute("SELECT status FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
        ]

        if pending_gates > 0 or any(s in ("needs_you", "blocked") for s in task_statuses):
            new_status = "waiting_decision"
            completed_at: float | None = None
        elif not task_statuses or any(s in ("running", "pending") for s in task_statuses):
            new_status = "active"
            completed_at = None
        elif any(s == "failed" for s in task_statuses):
            new_status = "failed"
            completed_at = now
        else:
            new_status = "completed"
            completed_at = now

        conn.execute(
            "UPDATE runs SET status = ?, updated_at = ?, completed_at = ? WHERE run_id = ?",
            (new_status, now, completed_at, run_id),
        )
        return new_status

    # --- Public Write APIs ---

    def ensure_run(
        self,
        run_id: str,
        kind: str = "engineering",
        repo_path: str | Path | None = None,
        title: str = "",
        spec_path: str | Path | None = None,
        status: str = "active",
    ) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        if kind not in VALID_RUN_KINDS:
            raise ValueError(f"Invalid run kind {kind!r}; expected one of {sorted(VALID_RUN_KINDS)}")
        if status not in VALID_RUN_STATUSES:
            raise ValueError(f"Invalid run status {status!r}; expected one of {sorted(VALID_RUN_STATUSES)}")

        clean_run_id = run_id.strip()
        repo_str = _canonical_path_str(repo_path)
        spec_str = str(Path(spec_path).expanduser()) if spec_path is not None and str(spec_path).strip() else None

        return self._run_write(
            lambda conn: self._ensure_run_in_tx(
                conn,
                clean_run_id,
                kind=kind,
                repo_path=repo_str,
                title=title or "",
                spec_path=spec_str,
                status=status,
            )
        )

    def record_task_start(
        self,
        run_id: str,
        task_id: str,
        role: str,
        title: str = "",
        worktree_path: str | Path | None = None,
    ) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(role, str) or not role.strip():
            raise ValueError("role must be a non-empty string")

        clean_run_id = run_id.strip()
        clean_task_id = task_id.strip()
        clean_role = role.strip()
        wt_str = _canonical_path_str(worktree_path)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            # Auto-ensure run exists if not created beforehand
            existing_run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (clean_run_id,)).fetchone()
            if existing_run is None:
                self._ensure_run_in_tx(conn, clean_run_id, now=now)

            existing_task = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?",
                (clean_run_id, clean_task_id),
            ).fetchone()
            if existing_task is None:
                eff_title = title.strip() or clean_task_id
                conn.execute(
                    """
                    INSERT INTO tasks (
                      run_id, task_id, role, title, worktree_path, status,
                      fail_count, summary, manifest_path, created_at, updated_at, completed_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'running', 0, NULL, NULL, ?, ?, NULL)
                    """,
                    (clean_run_id, clean_task_id, clean_role, eff_title, wt_str, now, now),
                )
            else:
                eff_title = title.strip() if title.strip() else existing_task["title"]
                eff_wt = wt_str if wt_str is not None else existing_task["worktree_path"]
                conn.execute(
                    """
                    UPDATE tasks
                    SET role = ?, title = ?, worktree_path = ?, status = 'running',
                        updated_at = ?, completed_at = NULL
                    WHERE run_id = ? AND task_id = ?
                    """,
                    (clean_role, eff_title, eff_wt, now, clean_run_id, clean_task_id),
                )

            self._recompute_run_status_in_tx(conn, clean_run_id, now)
            row = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?",
                (clean_run_id, clean_task_id),
            ).fetchone()
            return _row_to_dict(row)

        return self._run_write(_tx)

    def record_attempt_start(
        self,
        run_id: str,
        task_id: str,
        engine: str,
        model: str,
        effort: str | None = None,
        pid: int | None = None,
        cwd: str | Path | None = None,
    ) -> str:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(engine, str) or not engine.strip():
            raise ValueError("engine must be a non-empty string")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")

        clean_run_id = run_id.strip()
        clean_task_id = task_id.strip()
        clean_engine = engine.strip()
        clean_model = model.strip()
        clean_effort = effort.strip() if isinstance(effort, str) and effort.strip() else None
        clean_pid = int(pid) if pid is not None else None
        cwd_str = _canonical_path_str(cwd)
        attempt_id = f"att_{uuid.uuid4().hex[:16]}"

        def _tx(conn: sqlite3.Connection) -> str:
            now = time.time()
            # Ensure parent run and task exist so FK never fails
            if conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (clean_run_id,)).fetchone() is None:
                self._ensure_run_in_tx(conn, clean_run_id, now=now)
            if (
                conn.execute(
                    "SELECT 1 FROM tasks WHERE run_id = ? AND task_id = ?",
                    (clean_run_id, clean_task_id),
                ).fetchone()
                is None
            ):
                conn.execute(
                    """
                    INSERT INTO tasks (
                      run_id, task_id, role, title, worktree_path, status,
                      fail_count, summary, manifest_path, created_at, updated_at, completed_at
                    )
                    VALUES (?, ?, 'unknown', ?, NULL, 'running', 0, NULL, NULL, ?, ?, NULL)
                    """,
                    (clean_run_id, clean_task_id, clean_task_id, now, now),
                )

            conn.execute(
                """
                INSERT INTO attempts (
                  attempt_id, run_id, task_id, pid, cwd, engine, model, effort,
                  outcome, duration_ms, error_excerpt, started_at, finished_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', NULL, NULL, ?, NULL)
                """,
                (
                    attempt_id,
                    clean_run_id,
                    clean_task_id,
                    clean_pid,
                    cwd_str,
                    clean_engine,
                    clean_model,
                    clean_effort,
                    now,
                ),
            )
            return attempt_id

        return self._run_write(_tx)

    def record_attempt_finish(
        self,
        attempt_id: str,
        outcome: str,
        duration_ms: int | None = None,
        error_excerpt: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise ValueError("attempt_id must be a non-empty string")
        if outcome not in VALID_ATTEMPT_OUTCOMES:
            raise ValueError(
                f"Invalid attempt outcome {outcome!r}; expected one of {sorted(VALID_ATTEMPT_OUTCOMES)}"
            )

        clean_attempt_id = attempt_id.strip()
        sanitized_error = (
            sanitize_error_excerpt(error_excerpt, max_len=DEFAULT_ERROR_EXCERPT_MAX_LEN)
            if error_excerpt is not None
            else None
        )

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?",
                (clean_attempt_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Unknown attempt_id: {clean_attempt_id}")

            now = time.time()
            if duration_ms is None:
                computed_ms = max(0, int(round((now - float(existing["started_at"])) * 1000)))
            else:
                computed_ms = max(0, int(duration_ms))

            conn.execute(
                """
                UPDATE attempts
                SET outcome = ?, duration_ms = ?, error_excerpt = ?, finished_at = ?
                WHERE attempt_id = ?
                """,
                (outcome, computed_ms, sanitized_error, now, clean_attempt_id),
            )
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?",
                (clean_attempt_id,),
            ).fetchone()
            return _row_to_dict(row)

        return self._run_write(_tx)

    def record_task_finish(
        self,
        run_id: str,
        task_id: str,
        status: str,
        summary: str | None = None,
        manifest_path: str | Path | None = None,
        increment_fail: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if status not in VALID_TASK_STATUSES:
            raise ValueError(
                f"Invalid task status {status!r}; expected one of {sorted(VALID_TASK_STATUSES)}"
            )

        clean_run_id = run_id.strip()
        clean_task_id = task_id.strip()
        sanitized_summary = (
            sanitize_error_excerpt(summary, max_len=2000) if summary is not None else None
        )
        manifest_str = (
            str(Path(manifest_path).expanduser())
            if manifest_path is not None and str(manifest_path).strip()
            else None
        )

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?",
                (clean_run_id, clean_task_id),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Unknown task: ({clean_run_id!r}, {clean_task_id!r})")

            now = time.time()
            new_fail_count = int(existing["fail_count"]) + (1 if increment_fail else 0)
            new_summary = sanitized_summary if sanitized_summary is not None else existing["summary"]
            new_manifest = manifest_str if manifest_str is not None else existing["manifest_path"]
            completed_at = now if status in ("completed", "failed") else None

            conn.execute(
                """
                UPDATE tasks
                SET status = ?, fail_count = ?, summary = ?, manifest_path = ?,
                    updated_at = ?, completed_at = ?
                WHERE run_id = ? AND task_id = ?
                """,
                (
                    status,
                    new_fail_count,
                    new_summary,
                    new_manifest,
                    now,
                    completed_at,
                    clean_run_id,
                    clean_task_id,
                ),
            )
            run_status = self._recompute_run_status_in_tx(conn, clean_run_id, now)
            row = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?",
                (clean_run_id, clean_task_id),
            ).fetchone()
            result = _row_to_dict(row)
            result["run_status"] = run_status
            return result

        return self._run_write(_tx)

    def create_decision_gate(
        self,
        source: str,
        title: str,
        question: str,
        repo_or_channel: str = "",
        options: list[Any] | tuple[Any, ...] | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        artifact_ref: str | None = None,
    ) -> dict[str, Any]:
        if source not in VALID_GATE_SOURCES:
            raise ValueError(
                f"Invalid decision gate source {source!r}; expected one of {sorted(VALID_GATE_SOURCES)}"
            )
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question must be a non-empty string")
        if not isinstance(repo_or_channel, str):
            raise ValueError("repo_or_channel must be a string")

        clean_title = title.strip()
        clean_question = question.strip()
        clean_repo_or_channel = repo_or_channel.strip()
        clean_run_id = run_id.strip() if isinstance(run_id, str) and run_id.strip() else None
        clean_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
        clean_artifact = (
            artifact_ref.strip() if isinstance(artifact_ref, str) and artifact_ref.strip() else None
        )

        if options is None:
            options_list: list[Any] = []
        elif isinstance(options, (list, tuple)):
            options_list = list(options)
        else:
            raise ValueError("options must be a list, tuple, or None")

        # Mandatory PII & Secret Guard across all human-visible fields
        _check_gate_fields_for_pii(
            {
                "title": clean_title,
                "question": clean_question,
                "repo_or_channel": clean_repo_or_channel,
                "artifact_ref": clean_artifact,
                "options": options_list,
            }
        )

        options_json = json.dumps(options_list, ensure_ascii=False, allow_nan=False)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()

            # Prevent duplicate pending gates for the same logical decision
            existing = conn.execute(
                """
                SELECT * FROM decision_gates
                WHERE status = 'pending'
                  AND source = ?
                  AND repo_or_channel = ?
                  AND run_id IS ?
                  AND task_id IS ?
                  AND title = ?
                  AND question = ?
                  AND artifact_ref IS ?
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (
                    source,
                    clean_repo_or_channel,
                    clean_run_id,
                    clean_task_id,
                    clean_title,
                    clean_question,
                    clean_artifact,
                ),
            ).fetchone()
            if existing is not None:
                if clean_run_id is not None:
                    conn.execute(
                        """
                        UPDATE runs
                        SET status = 'waiting_decision', updated_at = ?, completed_at = NULL
                        WHERE run_id = ? AND status != 'cancelled'
                        """,
                        (now, clean_run_id),
                    )
                item = _hydrate_gate_row(existing, now=now)
                item["deduplicated"] = True
                return item

            if clean_run_id is not None:
                existing_run = conn.execute(
                    "SELECT status FROM runs WHERE run_id = ?",
                    (clean_run_id,),
                ).fetchone()
                if existing_run is None:
                    kind = (
                        "marketing"
                        if source == "postiz_draft"
                        else "moretech_ops"
                        if source == "zalo_campaign"
                        else "engineering"
                    )
                    self._ensure_run_in_tx(
                        conn,
                        clean_run_id,
                        kind=kind,
                        title=clean_title,
                        status="waiting_decision",
                        now=now,
                    )
                elif existing_run["status"] != "cancelled":
                    conn.execute(
                        """
                        UPDATE runs
                        SET status = 'waiting_decision', updated_at = ?, completed_at = NULL
                        WHERE run_id = ?
                        """,
                        (now, clean_run_id),
                    )

            gate_id = f"gate_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO decision_gates (
                  gate_id, run_id, task_id, source, repo_or_channel, title, question,
                  options_json, artifact_ref, status, resolution, resolved_by, created_at, resolved_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, NULL)
                """,
                (
                    gate_id,
                    clean_run_id,
                    clean_task_id,
                    source,
                    clean_repo_or_channel,
                    clean_title,
                    clean_question,
                    options_json,
                    clean_artifact,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM decision_gates WHERE gate_id = ?",
                (gate_id,),
            ).fetchone()
            item = _hydrate_gate_row(row, now=now)
            item["deduplicated"] = False
            return item

        return self._run_write(_tx)

    def resolve_decision_gate(
        self,
        gate_id: str,
        decision: str,
        resolution: str = "",
        resolved_by: str = "owner",
    ) -> dict[str, Any]:
        if not isinstance(gate_id, str) or not gate_id.strip():
            raise ValueError("gate_id must be a non-empty string")
        if decision not in VALID_GATE_RESOLUTIONS:
            raise ValueError(
                f"Invalid decision {decision!r}; expected one of {sorted(VALID_GATE_RESOLUTIONS)}"
            )
        if not isinstance(resolution, str):
            raise ValueError("resolution must be a string")
        if not isinstance(resolved_by, str) or not resolved_by.strip():
            raise ValueError("resolved_by must be a non-empty string")

        clean_gate_id = gate_id.strip()
        clean_resolution = resolution.strip()
        clean_resolved_by = resolved_by.strip()

        _check_gate_fields_for_pii(
            {
                "resolution": clean_resolution,
                "resolved_by": clean_resolved_by,
            }
        )

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            existing = conn.execute(
                "SELECT * FROM decision_gates WHERE gate_id = ?",
                (clean_gate_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Unknown gate_id: {clean_gate_id}")

            current_status = str(existing["status"])
            if current_status != "pending":
                hydrated = _hydrate_gate_row(existing, now=now)
                if current_status == decision:
                    hydrated["decision"] = current_status
                    hydrated["already_resolved"] = True
                    hydrated["conflict"] = False
                    return hydrated
                return {
                    "status": "conflict",
                    "conflict": True,
                    "already_resolved": True,
                    "gate_id": clean_gate_id,
                    "requested_decision": decision,
                    "existing_decision": current_status,
                    "existing_resolution": existing["resolution"],
                    "existing_resolved_by": existing["resolved_by"],
                    "resolved_at": existing["resolved_at"],
                    "gate": hydrated,
                }

            conn.execute(
                """
                UPDATE decision_gates
                SET status = ?, resolution = ?, resolved_by = ?, resolved_at = ?
                WHERE gate_id = ? AND status = 'pending'
                """,
                (decision, clean_resolution, clean_resolved_by, now, clean_gate_id),
            )

            run_id = existing["run_id"]
            if run_id is not None:
                remaining = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM decision_gates WHERE run_id = ? AND status = 'pending'",
                        (run_id,),
                    ).fetchone()[0]
                )
                if remaining == 0:
                    conn.execute(
                        """
                        UPDATE runs
                        SET status = 'active', updated_at = ?
                        WHERE run_id = ? AND status = 'waiting_decision'
                        """,
                        (now, run_id),
                    )

            updated = conn.execute(
                "SELECT * FROM decision_gates WHERE gate_id = ?",
                (clean_gate_id,),
            ).fetchone()
            result = _hydrate_gate_row(updated, now=now)
            result["decision"] = decision
            result["already_resolved"] = False
            result["conflict"] = False
            return result

        return self._run_write(_tx)

    # --- Public Read APIs ---

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        if not isinstance(run_id, str) or not run_id.strip():
            return None

        def _rx(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id.strip(),)).fetchone()
            return _row_to_dict(row) if row is not None else None

        return self._run_read(_rx)

    def get_task(self, run_id: str, task_id: str) -> dict[str, Any] | None:
        if not run_id or not task_id:
            return None

        def _rx(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?",
                (run_id.strip(), task_id.strip()),
            ).fetchone()
            return _row_to_dict(row) if row is not None else None

        return self._run_read(_rx)

    def get_gate(self, gate_id: str) -> dict[str, Any] | None:
        if not isinstance(gate_id, str) or not gate_id.strip():
            return None

        def _rx(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM decision_gates WHERE gate_id = ?",
                (gate_id.strip(),),
            ).fetchone()
            return _hydrate_gate_row(row, now=time.time()) if row is not None else None

        return self._run_read(_rx)

    def list_needs_you(
        self,
        status: str | None = "pending",
        source: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if status is not None and status != "all" and status not in VALID_GATE_STATUSES:
            raise ValueError(
                f"Invalid gate status {status!r}; expected one of {sorted(VALID_GATE_STATUSES)} or 'all'"
            )
        if source is not None and source not in VALID_GATE_SOURCES:
            raise ValueError(
                f"Invalid gate source {source!r}; expected one of {sorted(VALID_GATE_SOURCES)}"
            )
        eff_limit = _validate_limit(limit)

        def _rx(conn: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            clauses: list[str] = []
            params: list[Any] = []
            if status is not None and status != "all":
                clauses.append("status = ?")
                params.append(status)
            if source is not None:
                clauses.append("source = ?")
                params.append(source)

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            order_sql = "ORDER BY created_at ASC" if status == "pending" else "ORDER BY created_at DESC"
            params.append(eff_limit)

            rows = conn.execute(
                f"SELECT * FROM decision_gates {where_sql} {order_sql} LIMIT ?",
                params,
            ).fetchall()
            pending_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM decision_gates WHERE status = 'pending'"
                ).fetchone()[0]
            )
            items = [_hydrate_gate_row(r, now=now) for r in rows]
            return {
                "status": "ok",
                "filter_status": status,
                "filter_source": source,
                "count": len(items),
                "pending_total": pending_total,
                "items": items,
            }

        return self._run_read(_rx)

    def list_runs_status(
        self,
        repo_path: str | Path | None = None,
        include_completed: bool = False,
        recent_hours: float = 24.0,
        limit: int = 20,
    ) -> dict[str, Any]:
        eff_limit = _validate_limit(limit)
        eff_recent_hours = _validate_finite_hours(recent_hours, name="recent_hours", allow_zero=True)
        canonical_repo = _canonical_path_str(repo_path) if repo_path is not None else None
        raw_repo = str(repo_path).strip() if repo_path is not None and str(repo_path).strip() else None

        def _rx(conn: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            cutoff = now - eff_recent_hours * 3600.0

            clauses: list[str] = []
            params: list[Any] = []
            if canonical_repo is not None:
                if raw_repo and raw_repo != canonical_repo:
                    clauses.append("(repo_path = ? OR repo_path = ?)")
                    params.extend([canonical_repo, raw_repo])
                else:
                    clauses.append("repo_path = ?")
                    params.append(canonical_repo)

            if not include_completed:
                clauses.append(
                    "(status IN ('active', 'waiting_decision') OR updated_at >= ?)"
                )
                params.append(cutoff)

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(eff_limit)

            run_rows = conn.execute(
                f"""
                SELECT * FROM runs
                {where_sql}
                ORDER BY
                  CASE WHEN status IN ('active', 'waiting_decision') THEN 0 ELSE 1 END ASC,
                  updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

            run_ids = [str(r["run_id"]) for r in run_rows]

            # Batch-fetch tasks and pending gate counts (no N+1 queries)
            tasks_by_run: dict[str, list[dict[str, Any]]] = {rid: [] for rid in run_ids}
            gates_by_run: dict[str, int] = {rid: 0 for rid in run_ids}

            if run_ids:
                placeholders = ",".join("?" for _ in run_ids)
                task_rows = conn.execute(
                    f"""
                    SELECT * FROM tasks
                    WHERE run_id IN ({placeholders})
                    ORDER BY created_at ASC, task_id ASC
                    """,
                    run_ids,
                ).fetchall()
                for trow in task_rows:
                    tasks_by_run[str(trow["run_id"])].append(_row_to_dict(trow))

                gate_rows = conn.execute(
                    f"""
                    SELECT run_id, COUNT(*) AS cnt
                    FROM decision_gates
                    WHERE status = 'pending' AND run_id IN ({placeholders})
                    GROUP BY run_id
                    """,
                    run_ids,
                ).fetchall()
                for grow in gate_rows:
                    gates_by_run[str(grow["run_id"])] = int(grow["cnt"])

            if canonical_repo is None:
                needs_you_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM decision_gates WHERE status = 'pending'"
                    ).fetchone()[0]
                )
            else:
                if raw_repo and raw_repo != canonical_repo:
                    needs_you_count = int(
                        conn.execute(
                            """
                            SELECT COUNT(*) FROM decision_gates g
                            LEFT JOIN runs r ON g.run_id = r.run_id
                            WHERE g.status = 'pending'
                              AND (
                                r.repo_path IN (?, ?)
                                OR g.repo_or_channel IN (?, ?)
                              )
                            """,
                            (canonical_repo, raw_repo, canonical_repo, raw_repo),
                        ).fetchone()[0]
                    )
                else:
                    needs_you_count = int(
                        conn.execute(
                            """
                            SELECT COUNT(*) FROM decision_gates g
                            LEFT JOIN runs r ON g.run_id = r.run_id
                            WHERE g.status = 'pending'
                              AND (r.repo_path = ? OR g.repo_or_channel = ?)
                            """,
                            (canonical_repo, canonical_repo),
                        ).fetchone()[0]
                    )

            runs_out: list[dict[str, Any]] = []
            running_out: list[dict[str, Any]] = []
            recent_finished_out: list[dict[str, Any]] = []

            for rrow in run_rows:
                item = _row_to_dict(rrow)
                rid = str(item["run_id"])
                rtasks = tasks_by_run.get(rid, [])
                counts = {s: 0 for s in VALID_TASK_STATUSES}
                for t in rtasks:
                    st = str(t["status"])
                    if st in counts:
                        counts[st] += 1
                item["tasks"] = rtasks
                item["task_counts"] = counts
                item["pending_gates_count"] = gates_by_run.get(rid, 0)
                runs_out.append(item)

                if item["status"] in ("active", "waiting_decision") or counts["running"] > 0:
                    running_out.append(item)
                else:
                    recent_finished_out.append(item)

            return {
                "status": "ok",
                "running": running_out,
                "recent_finished": recent_finished_out,
                "needs_you_count": needs_you_count,
                "runs": runs_out,
            }

        return self._run_read(_rx)

    def list_attempts(
        self,
        window_hours: float | None = 24.0,
        engine: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        eff_window = (
            _validate_finite_hours(window_hours, name="window_hours", allow_zero=False)
            if window_hours is not None
            else None
        )

        def _rx(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            clauses: list[str] = []
            params: list[Any] = []
            if eff_window is not None:
                cutoff = time.time() - eff_window * 3600.0
                clauses.append("started_at >= ?")
                params.append(cutoff)
            if engine is not None and engine.strip():
                clauses.append("engine = ?")
                params.append(engine.strip())
            if model is not None and model.strip():
                clauses.append("model = ?")
                params.append(model.strip())

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM attempts {where_sql} ORDER BY started_at DESC, attempt_id DESC",
                params,
            ).fetchall()
            return [_row_to_dict(r) for r in rows]

        return self._run_read(_rx)

    def list_active_worktree_paths(self, repo_path: str | Path | None = None) -> set[str]:
        canonical_repo = _canonical_path_str(repo_path) if repo_path is not None else None
        raw_repo = str(repo_path).strip() if repo_path is not None and str(repo_path).strip() else None

        def _rx(conn: sqlite3.Connection) -> set[str]:
            clauses = [
                "t.worktree_path IS NOT NULL",
                "TRIM(t.worktree_path) != ''",
                "t.status IN ('running', 'needs_you', 'blocked')",
                "r.status IN ('active', 'waiting_decision')",
            ]
            params: list[Any] = []
            if canonical_repo is not None:
                if raw_repo and raw_repo != canonical_repo:
                    clauses.append("(r.repo_path = ? OR r.repo_path = ?)")
                    params.extend([canonical_repo, raw_repo])
                else:
                    clauses.append("r.repo_path = ?")
                    params.append(canonical_repo)

            rows = conn.execute(
                f"""
                SELECT DISTINCT t.worktree_path
                FROM tasks t
                JOIN runs r ON t.run_id = r.run_id
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchall()
            paths: set[str] = set()
            for r in rows:
                norm = _canonical_path_str(r["worktree_path"])
                if norm:
                    paths.add(norm)
            return paths

        return self._run_read(_rx)

    def list_known_repo_paths(self) -> list[str]:
        def _rx(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                """
                SELECT repo_path, MAX(updated_at) AS last_seen
                FROM runs
                WHERE repo_path IS NOT NULL AND TRIM(repo_path) != ''
                GROUP BY repo_path
                ORDER BY last_seen DESC
                """
            ).fetchall()
            seen: set[str] = set()
            result: list[str] = []
            for r in rows:
                norm = _canonical_path_str(r["repo_path"])
                if norm and norm not in seen:
                    seen.add(norm)
                    result.append(norm)
            return result

        return self._run_read(_rx)


# --- Top-level convenience wrappers for `company/tools.py` & `bin/crew` ---


def ensure_run(
    run_id: str,
    kind: str = "engineering",
    repo_path: str | Path | None = None,
    title: str = "",
    spec_path: str | Path | None = None,
    status: str = "active",
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).ensure_run(
        run_id=run_id,
        kind=kind,
        repo_path=repo_path,
        title=title,
        spec_path=spec_path,
        status=status,
    )


def record_task_start(
    run_id: str,
    task_id: str,
    role: str,
    title: str = "",
    worktree_path: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).record_task_start(
        run_id=run_id,
        task_id=task_id,
        role=role,
        title=title,
        worktree_path=worktree_path,
    )


def record_attempt_start(
    run_id: str,
    task_id: str,
    engine: str,
    model: str,
    effort: str | None = None,
    pid: int | None = None,
    cwd: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> str:
    return RunLedger(db_path).record_attempt_start(
        run_id=run_id,
        task_id=task_id,
        engine=engine,
        model=model,
        effort=effort,
        pid=pid,
        cwd=cwd,
    )


def record_attempt_finish(
    attempt_id: str,
    outcome: str,
    duration_ms: int | None = None,
    error_excerpt: str | None = None,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).record_attempt_finish(
        attempt_id=attempt_id,
        outcome=outcome,
        duration_ms=duration_ms,
        error_excerpt=error_excerpt,
    )


def record_task_finish(
    run_id: str,
    task_id: str,
    status: str,
    summary: str | None = None,
    manifest_path: str | Path | None = None,
    increment_fail: bool = False,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).record_task_finish(
        run_id=run_id,
        task_id=task_id,
        status=status,
        summary=summary,
        manifest_path=manifest_path,
        increment_fail=increment_fail,
    )


def create_decision_gate(
    source: str,
    title: str,
    question: str,
    repo_or_channel: str = "",
    options: list[Any] | tuple[Any, ...] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    artifact_ref: str | None = None,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).create_decision_gate(
        source=source,
        title=title,
        question=question,
        repo_or_channel=repo_or_channel,
        options=options,
        run_id=run_id,
        task_id=task_id,
        artifact_ref=artifact_ref,
    )


def resolve_decision_gate(
    gate_id: str,
    decision: str,
    resolution: str = "",
    resolved_by: str = "owner",
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).resolve_decision_gate(
        gate_id=gate_id,
        decision=decision,
        resolution=resolution,
        resolved_by=resolved_by,
    )


def list_needs_you(
    status: str | None = "pending",
    source: str | None = None,
    limit: int = 50,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).list_needs_you(
        status=status,
        source=source,
        limit=limit,
    )


def list_runs_status(
    repo_path: str | Path | None = None,
    include_completed: bool = False,
    recent_hours: float = 24.0,
    limit: int = 20,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    return RunLedger(db_path).list_runs_status(
        repo_path=repo_path,
        include_completed=include_completed,
        recent_hours=recent_hours,
        limit=limit,
    )


def list_attempts(
    window_hours: float | None = 24.0,
    engine: str | None = None,
    model: str | None = None,
    *,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    return RunLedger(db_path).list_attempts(
        window_hours=window_hours,
        engine=engine,
        model=model,
    )


def list_active_worktree_paths(
    repo_path: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> set[str]:
    return RunLedger(db_path).list_active_worktree_paths(repo_path=repo_path)


def list_known_repo_paths(*, db_path: str | Path | None = None) -> list[str]:
    return RunLedger(db_path).list_known_repo_paths()
