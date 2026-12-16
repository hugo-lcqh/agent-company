"""Ratchet gates, git-diff secret scanning, and new-file line budget checks.

Pure Python 3.12+ standard library implementation providing opt-in static quality
and security gates for repositories:
- `scan_git_diff_secrets`: scans newly added diff lines (`+`) and untracked files
  for leaked secrets and accidentally added sensitive files without ever echoing
  raw secret values.
- `check_new_file_line_budget`: enforces maximum line count on newly added git
  files only (`A` / `??`), ignoring existing files, symlinks, and binaries.
- `run_ratchet_check`: executes trusted/approved lint or typecheck commands in a
  scrubbed environment and enforces violation count <= JSON baseline (fail-closed
  against untrusted repo RCE when `allow_exec=False`).
- `run_static_gates`: orchestrates all static gates configured under `.agent-company.json`
  `"gate"` (reusing `lib.worktree_ops.load_repo_config`).
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

from . import worktree_ops

DEFAULT_MAX_FILE_BYTES = 1_048_576  # 1 MiB
BINARY_SNIFF_BYTES = 8_192  # 8 KiB
MAX_BASELINE_BYTES = 262_144  # 256 KiB
DEFAULT_MAX_NEW_FILE_LINES = 500
DEFAULT_RATCHET_TIMEOUT_SEC = 120
GIT_CMD_TIMEOUT_SEC = 30.0
MAX_PREVIEW_LEN = 160
MAX_OUTPUT_PREVIEW_LEN = 1_000

_GIT_ENV_SCRUB_KEYS = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
)

_SENSITIVE_ENV_RE = re.compile(
    r"(^POSTIZ_|^ZALO|KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION|"
    r"^SSH_AUTH_SOCK$|^AWS_|^GCP_|^GOOGLE_APPLICATION|^AZURE_|^ANTHROPIC_|^OPENAI_|"
    r"^GEMINI_|^GITHUB_|^GH_|^NPM_|^PYPI_)",
    re.IGNORECASE,
)

_SAFE_GATE_ENV_ALLOWLIST = frozenset(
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
        "VIRTUAL_ENV",
        "NODE_ENV",
        "PYTHONDONTWRITEBYTECODE",
        "NO_COLOR",
        "CI",
    }
)

# --- Sensitive filenames ---

_ALLOWED_ENV_TEMPLATES = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)
_SSH_PRIVATE_KEY_NAMES = frozenset({"id_rsa", "id_ed25519"})

# --- Linear O(N) ReDoS-safe secret detection patterns ---

_REDACTED_PLACEHOLDER_RE = re.compile(r"\[REDACTED(?::[A-Za-z0-9_-]{1,32})?\]")

_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]{0,65536}?"
    r"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|$)"
)

_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key_sk",
        re.compile(r"\bsk-(?:(?:proj|ant|live|test)-)?(?>[A-Za-z0-9_-]{16,})\b"),
    ),
    ("api_key_google", re.compile(r"\bAIza(?>[0-9A-Za-z_-]{30,})\b")),
    ("github_token", re.compile(r"\bgh[pousr]_(?>[A-Za-z0-9]{20,})\b")),
    ("github_pat", re.compile(r"\bgithub_pat_(?>[A-Za-z0-9_]{20,})\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-(?>[A-Za-z0-9-]{10,})\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
)

_BEARER_RE = re.compile(
    r"(?i)(\bBearer(?>[ \t]{1,4}))(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[A-Za-z0-9._~+/=-]{16,}))"
)

_BASIC_AUTH_RE = re.compile(
    r"(?i)(\bAuthorization[\"']?(?>[ \t]{0,4}[:=][ \t]{0,4})[\"']?Basic(?>[ \t]{1,4}))"
    r"(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[A-Za-z0-9+/=-]{12,}))"
)

_SECRET_ASSIGN_RE = re.compile(
    r"(?i)"
    r"("
    r"[\"']?(?<![A-Z0-9_-])"
    r"(?:[A-Z0-9_-]{0,64}(?:API[-_]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE[-_]?KEY(?:[-_]?ID)?|ACCESS[-_]?KEY(?:[-_]?ID)?)|x-api-key)"
    r"[\"']?"
    r"(?>[ \t]{0,4}[:=][ \t]{0,4})"
    r")"
    r"(?:"
    r"\"((?>[^\"\r\n]{6,}))\""
    r"|'((?>[^'\r\n]{6,}))'"
    r"|(\[REDACTED(?>[^\s\"';,}\r\n]*)|(?>[^\s\"'`<>},;\])\r\n]{6,}))"
    r")"
)

_PLACEHOLDER_EXACT = frozenset(
    {
        "changeme",
        "change_me",
        "change-me",
        "your_api_key",
        "your-api-key",
        "your_secret",
        "your-secret",
        "your_token",
        "your-token",
        "your_password",
        "your-password",
        "your_key",
        "your-key",
        "your_api_key_here",
        "your-api-key-here",
        "example",
        "example_key",
        "example-key",
        "example_secret",
        "example-secret",
        "example_token",
        "example-token",
        "example_password",
        "example-password",
        "sample",
        "placeholder",
        "dummy",
        "redacted",
        "masked",
        "replace_me",
        "replace-me",
        "replaceme",
        "insert_here",
        "insert-here",
        "test_key",
        "test_secret",
        "test_token",
        "test_password",
        "fake_key",
        "fake_secret",
        "fake_token",
        "fake_password",
        "none",
        "null",
        "true",
        "false",
        "undefined",
        "localhost",
    }
)

_PLACEHOLDER_PREFIXES = (
    "your_",
    "your-",
    "example_",
    "example-",
    "sample_",
    "sample-",
    "placeholder_",
    "placeholder-",
    "changeme_",
    "changeme-",
    "change_me_",
    "change-me-",
    "replace_",
    "replace-",
    "insert_",
    "insert-",
    "dummy_",
    "dummy-",
    "fake_",
    "fake-",
)

_CODE_EXPR_PREFIXES = (
    "os.environ",
    "os.getenv",
    "process.env.",
    "import.meta.env.",
    "self.",
    "cls.",
    "config.",
    "settings.",
    "args.",
    "kwargs.",
    "env.",
)

_UNQUOTED_CODE_IDENTIFIERS = frozenset(
    {
        "api_key",
        "apikey",
        "secret_key",
        "access_token",
        "auth_token",
        "refresh_token",
        "bearer_token",
        "private_key",
        "client_secret",
        "password",
        "passwd",
        "secret",
        "token",
        "credential",
        "credentials",
    }
)

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_SUMMARY_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^All checks passed!?$", re.IGNORECASE),
    re.compile(r"^Success:\s*no issues found\b", re.IGNORECASE),
    re.compile(r"^Found\s+\d+\s+(?:error|warning|issue|violation)s?\b", re.IGNORECASE),
    re.compile(r"^\[\*\]\s+\d+\s+fixable\b", re.IGNORECASE),
    re.compile(r"^No\s+(?:errors?|issues?|violations?)\s+found\b", re.IGNORECASE),
    re.compile(r"^0\s+(?:errors?|warnings?|issues?|violations?)\b", re.IGNORECASE),
)


class _DuplicateKeyError(ValueError):
    """Raised when a JSON object contains duplicate keys."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_real_positive_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_SCRUB_KEYS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    args: list[str],
    cwd: Path,
    *,
    text: bool = False,
    timeout: float = GIT_CMD_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(cwd),
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=text,
        check=False,
        timeout=timeout,
    )


def _verify_git_worktree(worktree_path: str | Path) -> tuple[Path | None, str | None]:
    raw = str(worktree_path)
    if "\x00" in raw:
        return None, "worktree_path must not contain null bytes."
    try:
        wt_root = Path(os.path.realpath(worktree_path))
    except OSError as exc:
        return None, f"Cannot resolve worktree_path: {exc}"
    if not wt_root.is_dir():
        return None, f"worktree_path does not exist or is not a directory: {worktree_path}"
    try:
        res = _run_git(["rev-parse", "--is-inside-work-tree"], wt_root, text=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"Failed to run git in worktree_path: {exc}"
    if res.returncode != 0 or (res.stdout or "").strip() != "true":
        return None, f"Not a git working tree: {worktree_path}"
    return wt_root, None


def _has_head_commit(wt_root: Path) -> bool:
    res = _run_git(["rev-parse", "--verify", "--quiet", "HEAD"], wt_root, text=True)
    return res.returncode == 0


def _validate_intermediate_parents_within(root: Path, rel: str, real_root: Path) -> tuple[bool, str | None]:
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
                return False, f"intermediate symlink '{part}' escapes worktree root"
        elif not stat.S_ISDIR(st.st_mode):
            return False, f"intermediate path '{part}' is not a directory"
    return True, None


def _read_regular_file_bounded(
    path: Path, max_bytes: int, label: str
) -> tuple[bytes | None, str | None]:
    """Safely read a regular non-symlink file up to `max_bytes` using O_NOFOLLOW."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"{label}: cannot stat file: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular_file"
    if st.st_size > max_bytes:
        return None, "exceeds_max_bytes"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"{label}: cannot open safely: {exc}"

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, "not_regular_file"
        if fst.st_size > max_bytes:
            return None, "exceeds_max_bytes"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "exceeds_max_bytes"
            chunks.append(chunk)
        return b"".join(chunks), None
    finally:
        os.close(fd)


def _unquote_git_path(raw: str) -> str:
    """Decode git C-style quoted path if wrapped in double quotes."""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        out = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    out.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc_map = {"n": 10, "r": 13, "t": 9, "\\": 92, '"': 34, "a": 7, "b": 8, "f": 12, "v": 11}
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
            out.extend(ch.encode("utf-8", errors="replace"))
            i += 1
        return out.decode("utf-8", errors="replace")
    return raw


def _sensitive_filename_rule(rel_path: str) -> str | None:
    """Return rule name if `rel_path` matches a sensitive secret filename, else None."""
    name = Path(rel_path).name.lower()
    if not name:
        return None
    if name == ".env":
        return "sensitive_file_env"
    if name.startswith(".env."):
        if name in _ALLOWED_ENV_TEMPLATES:
            return None
        return "sensitive_file_env"
    if name == "postiz.env":
        return "sensitive_file_env"
    if name == "keys.json":
        return "sensitive_file_keys"
    if name.endswith(".pem"):
        return "sensitive_file_pem"
    if name.endswith(".key"):
        return "sensitive_file_key"
    if name in _SSH_PRIVATE_KEY_NAMES:
        return "sensitive_file_ssh_key"
    return None


def _extract_secret_assign_value(match: re.Match[str]) -> tuple[str, str]:
    if match.group(2) is not None:
        return match.group(2), '"'
    if match.group(3) is not None:
        return match.group(3), "'"
    return match.group(4) or "", ""


def _is_placeholder_secret(value: str, quote: str = "") -> bool:
    """Return True if `value` is clearly a redacted marker, placeholder, or code reference."""
    val = value.strip()
    if len(val) < 6:
        return True
    if _REDACTED_PLACEHOLDER_RE.fullmatch(val):
        return True
    if val.startswith("$"):
        return True
    if (val.startswith("<") and val.endswith(">")) or (val.startswith("{{") and val.endswith("}}")):
        return True
    if val.startswith("%(") and val.endswith(")s"):
        return True
    if len(set(val)) == 1:
        return True

    low = val.lower()
    if low in _PLACEHOLDER_EXACT:
        return True
    if any(low.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES):
        return True
    if ("example" in low or "placeholder" in low or "changeme" in low) and len(low) <= 48:
        return True

    if quote == "":
        if "(" in val or ")" in val:
            return True
        if any(low.startswith(prefix) for prefix in _CODE_EXPR_PREFIXES):
            return True
        if low.rstrip(",") in _UNQUOTED_CODE_IDENTIFIERS:
            return True

    return False


def redact_secrets_in_text(text: str, max_len: int | None = None) -> str:
    """Redact all recognized secret patterns in `text` so raw values never leak."""
    if not text:
        return ""

    cleaned = text.replace("\x00", "")
    cleaned = _PEM_BLOCK_RE.sub("[REDACTED]", cleaned)
    cleaned = _PEM_HEADER_RE.sub("[REDACTED]", cleaned)

    for _, pattern in _TOKEN_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)

    def _redact_bearer(match: re.Match[str]) -> str:
        val = match.group(2)
        if _is_placeholder_secret(val):
            return match.group(0)
        return f"{match.group(1)}[REDACTED]"

    cleaned = _BEARER_RE.sub(_redact_bearer, cleaned)

    def _redact_basic(match: re.Match[str]) -> str:
        val = match.group(2)
        if _is_placeholder_secret(val):
            return match.group(0)
        return f"{match.group(1)}[REDACTED]"

    cleaned = _BASIC_AUTH_RE.sub(_redact_basic, cleaned)

    def _redact_assign(match: re.Match[str]) -> str:
        val, quote = _extract_secret_assign_value(match)
        if _is_placeholder_secret(val, quote):
            return match.group(0)
        return f"{match.group(1)}{quote}[REDACTED]{quote}"

    cleaned = _SECRET_ASSIGN_RE.sub(_redact_assign, cleaned)
    cleaned = cleaned.strip()

    if max_len is not None and max_len > 0 and len(cleaned) > max_len:
        if max_len <= 3:
            return cleaned[:max_len]
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _build_safe_preview(line: str, raw_secrets: list[str]) -> str:
    """Produce a bounded preview with all detected secrets guaranteed redacted."""
    preview = redact_secrets_in_text(line)
    # Defense in depth: ensure no captured raw secret substring remains verbatim.
    for raw in raw_secrets:
        if raw and raw in preview:
            preview = preview.replace(raw, "[REDACTED]")
    if len(preview) > MAX_PREVIEW_LEN:
        preview = preview[: MAX_PREVIEW_LEN - 3].rstrip() + "..."
    return preview


def _scan_line_for_secrets(line: str) -> list[tuple[str, str]]:
    """Scan a single text line for secret patterns; return `[(rule, safe_preview), ...]`."""
    if not line or not line.strip():
        return []

    matched_rules: list[str] = []
    raw_secrets: list[str] = []
    specific_values: list[str] = []

    def _record(rule: str, raw_val: str) -> None:
        if rule not in matched_rules:
            matched_rules.append(rule)
        if raw_val:
            raw_secrets.append(raw_val)

    # 1. PEM private key header
    pem_match = _PEM_HEADER_RE.search(line)
    if pem_match:
        _record("private_key", pem_match.group(0))
        specific_values.append(pem_match.group(0))

    # 2. Provider tokens (sk-, AIza, ghp_, github_pat_, xox*-)
    for rule_name, pattern in _TOKEN_PATTERNS:
        for m in pattern.finditer(line):
            _record(rule_name, m.group(0))
            specific_values.append(m.group(0))

    # 3. Bearer & Basic auth tokens
    for m in _BEARER_RE.finditer(line):
        val = m.group(2)
        if not _is_placeholder_secret(val):
            _record("bearer_token", val)
            specific_values.append(val)

    for m in _BASIC_AUTH_RE.finditer(line):
        val = m.group(2)
        if not _is_placeholder_secret(val):
            _record("basic_auth", val)
            specific_values.append(val)

    # 4. Generic secret assignment (skip if this exact value already matched a specific rule)
    for m in _SECRET_ASSIGN_RE.finditer(line):
        val, quote = _extract_secret_assign_value(m)
        if not _is_placeholder_secret(val, quote):
            already_covered = any(val in sv or sv in val for sv in specific_values)
            if not already_covered:
                _record("secret_assignment", val)
            else:
                raw_secrets.append(val)

    if not matched_rules:
        return []

    preview = _build_safe_preview(line, raw_secrets)
    return [(rule, preview) for rule in matched_rules]


def _parse_porcelain_z(raw_bytes: bytes) -> list[tuple[str, str]]:
    """Parse `git status --porcelain -z` output into `[(xy_status, path), ...]`."""
    entries: list[tuple[str, str]] = []
    if not raw_bytes:
        return entries
    tokens = raw_bytes.split(b"\x00")
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4:
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = tok[3:].decode("utf-8", errors="replace")
        entries.append((xy, path))
        # In `-z` format, renames and copies include an extra NUL-terminated orig_path.
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1
    return entries


def _parse_unified0_diff(
    diff_text: str,
    wt_root: Path,
    max_file_bytes: int,
    scanned_files: set[str],
    skipped_files: list[dict[str, str]],
    skipped_seen: set[tuple[str, str]],
    findings: list[dict[str, Any]],
    finding_seen: set[tuple[str, int, str]],
) -> None:
    """Parse `git diff --unified=0` text and scan added (`+`) lines."""
    current_file: str | None = None
    skip_current_file = False
    is_symlink_mode = False
    old_remaining = 0
    new_remaining = 0
    cur_new_line = 0

    def _add_skip(rel: str, reason: str) -> None:
        key = (rel, reason)
        if key not in skipped_seen:
            skipped_seen.add(key)
            skipped_files.append({"file": rel, "reason": reason})

    def _add_finding(rel: str, line_no: int, rule: str, preview: str) -> None:
        key = (rel, line_no, rule)
        if key not in finding_seen:
            finding_seen.add(key)
            findings.append(
                {
                    "file": rel,
                    "line": line_no,
                    "rule": rule,
                    "preview": preview,
                }
            )

    for raw_line in diff_text.splitlines():
        if old_remaining > 0 or new_remaining > 0:
            if raw_line.startswith("+") and new_remaining > 0:
                if current_file and not skip_current_file and not is_symlink_mode:
                    scanned_files.add(current_file)
                    content = raw_line[1:]
                    for rule, preview in _scan_line_for_secrets(content):
                        _add_finding(current_file, cur_new_line, rule, preview)
                cur_new_line += 1
                new_remaining -= 1
                continue
            if raw_line.startswith("-") and old_remaining > 0:
                old_remaining -= 1
                continue
            if raw_line.startswith("\\ No newline"):
                continue
            # Unexpected line ends hunk state; fall through to header parsing.
            old_remaining = 0
            new_remaining = 0

        if raw_line.startswith("diff --git "):
            current_file = None
            skip_current_file = False
            is_symlink_mode = False
            old_remaining = 0
            new_remaining = 0
            continue

        if (
            raw_line.startswith(("new file mode 120000", "new mode 120000"))
            or (raw_line.startswith("index ") and raw_line.endswith(" 120000"))
        ):
            is_symlink_mode = True
            continue

        if raw_line.startswith("Binary files ") and raw_line.endswith(" differ"):
            # Extract destination path after ` and b/` if present
            marker = " and b/"
            idx = raw_line.find(marker)
            if idx != -1:
                b_path = raw_line[idx + len(marker) : -len(" differ")]
                _add_skip(_unquote_git_path(b_path), "binary")
            skip_current_file = True
            continue

        if raw_line.startswith("+++ "):
            target = raw_line[4:]
            if target == "/dev/null":
                current_file = None
                skip_current_file = True
                continue
            unquoted = _unquote_git_path(target)
            if unquoted.startswith("b/"):
                unquoted = unquoted[2:]
            current_file = unquoted
            skip_current_file = False

            if is_symlink_mode:
                _add_skip(current_file, "symlink")
                skip_current_file = True
                continue

            # Check on-disk symlink or size limit safely without following symlinks
            if worktree_ops.is_safe_relative_path(current_file):
                ok_parents, _ = _validate_intermediate_parents_within(wt_root, current_file, wt_root)
                if ok_parents:
                    disk_path = wt_root / current_file
                    try:
                        st = os.lstat(disk_path)
                    except OSError:
                        st = None
                    if st is not None:
                        if stat.S_ISLNK(st.st_mode):
                            _add_skip(current_file, "symlink")
                            skip_current_file = True
                            continue
                        if stat.S_ISREG(st.st_mode) and st.st_size > max_file_bytes:
                            _add_skip(current_file, "exceeds_max_bytes")
                            skip_current_file = True
                            continue
            continue

        if raw_line.startswith("@@ "):
            m = _HUNK_HEADER_RE.match(raw_line)
            if m:
                old_remaining = int(m.group(1)) if m.group(1) is not None else 1
                cur_new_line = int(m.group(2))
                new_remaining = int(m.group(3)) if m.group(3) is not None else 1
            continue


def scan_git_diff_secrets(
    worktree_path: str = ".",
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> dict[str, Any]:
    """Scan newly added git diff lines and untracked files for secrets and sensitive filenames.

    Never echoes raw secret values in findings or previews.
    """
    if not _is_real_int(max_file_bytes) or max_file_bytes < 0:
        raise ValueError("max_file_bytes must be a non-negative integer.")

    wt_root, err = _verify_git_worktree(worktree_path)
    if wt_root is None:
        return {
            "passed": False,
            "error": err,
            "findings": [],
            "scanned_files": 0,
            "skipped_files": [],
        }

    findings: list[dict[str, Any]] = []
    finding_seen: set[tuple[str, int, str]] = set()
    scanned_files: set[str] = set()
    skipped_files: list[dict[str, str]] = []
    skipped_seen: set[tuple[str, str]] = set()

    def _add_skip(rel: str, reason: str) -> None:
        key = (rel, reason)
        if key not in skipped_seen:
            skipped_seen.add(key)
            skipped_files.append({"file": rel, "reason": reason})

    def _add_finding(rel: str, line_no: int, rule: str, preview: str) -> None:
        key = (rel, line_no, rule)
        if key not in finding_seen:
            finding_seen.add(key)
            findings.append(
                {
                    "file": rel,
                    "line": line_no,
                    "rule": rule,
                    "preview": preview,
                }
            )

    # 1. Inspect porcelain status for newly added / renamed / copied sensitive filenames
    try:
        status_res = _run_git(["status", "--porcelain", "-z", "--untracked-files=all"], wt_root, text=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "passed": False,
            "error": f"git status failed: {exc}",
            "findings": [],
            "scanned_files": 0,
            "skipped_files": [],
        }

    if status_res.returncode != 0:
        err_msg = (status_res.stderr or b"").decode("utf-8", errors="replace").strip()
        return {
            "passed": False,
            "error": f"git status failed: {err_msg}",
            "findings": [],
            "scanned_files": 0,
            "skipped_files": [],
        }

    for xy, rel in _parse_porcelain_z(status_res.stdout or b""):
        is_new_or_untracked = (
            xy == "??"
            or (xy[0] in ("A", "C", "R") and xy[1] != "D")
            or xy[1] == "A"
        )
        if not is_new_or_untracked:
            continue
        # Skip symlinks before flagging or reading
        if worktree_ops.is_safe_relative_path(rel):
            ok_parents, _ = _validate_intermediate_parents_within(wt_root, rel, wt_root)
            if ok_parents:
                try:
                    st = os.lstat(wt_root / rel)
                    if stat.S_ISLNK(st.st_mode):
                        _add_skip(rel, "symlink")
                        continue
                except OSError:
                    pass
        fname_rule = _sensitive_filename_rule(rel)
        if fname_rule is not None:
            scanned_files.add(rel)
            _add_finding(
                rel,
                0,
                fname_rule,
                f"Sensitive file added/untracked: {Path(rel).name} [REDACTED]",
            )

    # 2. Scan git diff added (`+`) lines
    has_head = _has_head_commit(wt_root)
    diff_commands: list[list[str]] = (
        [["diff", "HEAD", "--unified=0", "--no-color", "--no-ext-diff"]]
        if has_head
        else [
            ["diff", "--cached", "--unified=0", "--no-color", "--no-ext-diff"],
            ["diff", "--unified=0", "--no-color", "--no-ext-diff"],
        ]
    )

    for diff_args in diff_commands:
        try:
            diff_res = _run_git(diff_args, wt_root, text=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "passed": False,
                "error": f"git diff failed: {exc}",
                "findings": findings,
                "scanned_files": len(scanned_files),
                "skipped_files": skipped_files,
            }
        if diff_res.returncode != 0:
            err_msg = (diff_res.stderr or b"").decode("utf-8", errors="replace").strip()
            return {
                "passed": False,
                "error": f"git diff failed: {err_msg}",
                "findings": findings,
                "scanned_files": len(scanned_files),
                "skipped_files": skipped_files,
            }
        diff_text = (diff_res.stdout or b"").decode("utf-8", errors="replace")
        if diff_text:
            _parse_unified0_diff(
                diff_text,
                wt_root,
                max_file_bytes,
                scanned_files,
                skipped_files,
                skipped_seen,
                findings,
                finding_seen,
            )

    # 3. Scan untracked non-ignored files (`git ls-files --others --exclude-standard -z`)
    try:
        ls_res = _run_git(["ls-files", "--others", "--exclude-standard", "-z"], wt_root, text=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "passed": False,
            "error": f"git ls-files failed: {exc}",
            "findings": findings,
            "scanned_files": len(scanned_files),
            "skipped_files": skipped_files,
        }

    if ls_res.returncode != 0:
        err_msg = (ls_res.stderr or b"").decode("utf-8", errors="replace").strip()
        return {
            "passed": False,
            "error": f"git ls-files failed: {err_msg}",
            "findings": findings,
            "scanned_files": len(scanned_files),
            "skipped_files": skipped_files,
        }

    for raw_rel in (ls_res.stdout or b"").split(b"\x00"):
        if not raw_rel:
            continue
        rel = raw_rel.decode("utf-8", errors="replace")
        if not worktree_ops.is_safe_relative_path(rel):
            _add_skip(rel, "unsafe_path")
            continue
        ok_parents, _ = _validate_intermediate_parents_within(wt_root, rel, wt_root)
        if not ok_parents:
            _add_skip(rel, "unsafe_parent")
            continue

        file_path = wt_root / rel
        raw_bytes, read_err = _read_regular_file_bounded(file_path, max_file_bytes, rel)
        if read_err is not None:
            if read_err in ("symlink", "exceeds_max_bytes", "not_regular_file", "missing"):
                if read_err != "missing":
                    _add_skip(rel, read_err)
            else:
                _add_skip(rel, "unreadable")
            continue
        assert raw_bytes is not None

        if b"\x00" in raw_bytes[:BINARY_SNIFF_BYTES]:
            _add_skip(rel, "binary")
            continue

        scanned_files.add(rel)
        text = raw_bytes.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            for rule, preview in _scan_line_for_secrets(line):
                _add_finding(rel, line_no, rule, preview)

    return {
        "passed": len(findings) == 0,
        "findings": findings,
        "scanned_files": len(scanned_files),
        "skipped_files": skipped_files,
    }


def _count_file_lines_streaming(path: Path) -> tuple[int | None, str | None]:
    """Count lines in a regular non-symlink non-binary file using O(1) memory."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"

    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular_file"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, "not_regular_file"

        first_chunk = os.read(fd, BINARY_SNIFF_BYTES)
        if not first_chunk:
            return 0, None
        if b"\x00" in first_chunk:
            return None, "binary"

        newlines = first_chunk.count(b"\n")
        last_byte = first_chunk[-1:]

        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            newlines += chunk.count(b"\n")
            last_byte = chunk[-1:]

        line_count = newlines if last_byte == b"\n" else newlines + 1
        return line_count, None
    finally:
        os.close(fd)


def check_new_file_line_budget(
    worktree_path: str = ".",
    max_lines: int = DEFAULT_MAX_NEW_FILE_LINES,
) -> dict[str, Any]:
    """Enforce a maximum line count on newly added git files (`A` / `??`) only."""
    if not _is_real_int(max_lines) or max_lines <= 0:
        raise ValueError("max_lines must be a positive integer.")

    wt_root, err = _verify_git_worktree(worktree_path)
    if wt_root is None:
        return {
            "passed": False,
            "error": err,
            "max_lines": max_lines,
            "checked_files": 0,
            "violations": [],
            "skipped_files": [],
        }

    try:
        status_res = _run_git(
            ["status", "--porcelain", "-z", "--untracked-files=all"],
            wt_root,
            text=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "passed": False,
            "error": f"git status failed: {exc}",
            "max_lines": max_lines,
            "checked_files": 0,
            "violations": [],
            "skipped_files": [],
        }

    if status_res.returncode != 0:
        err_msg = (status_res.stderr or b"").decode("utf-8", errors="replace").strip()
        return {
            "passed": False,
            "error": f"git status failed: {err_msg}",
            "max_lines": max_lines,
            "checked_files": 0,
            "violations": [],
            "skipped_files": [],
        }

    violations: list[dict[str, Any]] = []
    skipped_files: list[dict[str, str]] = []
    checked_files = 0
    seen_paths: set[str] = set()

    for xy, rel in _parse_porcelain_z(status_res.stdout or b""):
        is_new_file = xy == "??" or (xy[0] == "A" and xy[1] != "D") or xy[1] == "A"
        if not is_new_file:
            continue
        if rel in seen_paths:
            continue
        seen_paths.add(rel)

        if not worktree_ops.is_safe_relative_path(rel):
            skipped_files.append({"file": rel, "reason": "unsafe_path"})
            continue
        ok_parents, _ = _validate_intermediate_parents_within(wt_root, rel, wt_root)
        if not ok_parents:
            skipped_files.append({"file": rel, "reason": "unsafe_parent"})
            continue

        line_count, skip_reason = _count_file_lines_streaming(wt_root / rel)
        if skip_reason is not None:
            if skip_reason != "missing":
                skipped_files.append({"file": rel, "reason": skip_reason})
            continue
        assert line_count is not None

        checked_files += 1
        if line_count > max_lines:
            violations.append(
                {
                    "file": rel,
                    "lines": line_count,
                    "max_lines": max_lines,
                    "excess": line_count - max_lines,
                }
            )

    return {
        "passed": len(violations) == 0,
        "max_lines": max_lines,
        "checked_files": checked_files,
        "violations": violations,
        "skipped_files": skipped_files,
    }


def gate_hook_kind(check_name: str) -> str:
    """Return the canonical trust-store hook kind for a ratchet gate check."""
    return f"gate:{check_name.strip()}"


def build_gate_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build a strictly scrubbed environment dict for executing repo gate commands."""
    source_env = os.environ if base_env is None else base_env
    scrubbed: dict[str, str] = {}
    for key, value in source_env.items():
        if key not in _SAFE_GATE_ENV_ALLOWLIST:
            continue
        if _SENSITIVE_ENV_RE.search(key):
            continue
        scrubbed[key] = value
    scrubbed["GIT_TERMINAL_PROMPT"] = "0"
    return scrubbed


def _load_ratchet_baseline(
    wt_root: Path,
    baseline_file: str,
    check_name: str,
) -> tuple[int | None, str | None, str | None]:
    """Safely load and validate a ratchet baseline JSON inside `wt_root`.

    Returns `(baseline_value, normalized_rel_path, error_message)`.
    """
    if not isinstance(baseline_file, str) or not baseline_file.strip():
        return None, None, "baseline_file must be a non-empty relative path."

    norm = worktree_ops.normalize_relative_path(baseline_file)
    if not worktree_ops.is_safe_relative_path(norm):
        return None, None, f"Refusing unsafe baseline_file path (traversal/absolute/.git): {baseline_file!r}"

    ok_parents, parent_err = _validate_intermediate_parents_within(wt_root, norm, wt_root)
    if not ok_parents:
        return None, norm, f"Refusing baseline_file with unsafe parent: {parent_err}"

    target = wt_root / norm
    raw_bytes, read_err = _read_regular_file_bounded(target, MAX_BASELINE_BYTES, "baseline_file")
    if read_err is not None:
        if read_err == "missing":
            return None, norm, f"Baseline file not found: {norm}"
        if read_err == "symlink":
            return None, norm, f"Refusing symlink baseline_file: {norm}"
        if read_err == "exceeds_max_bytes":
            return None, norm, f"Baseline file exceeds {MAX_BASELINE_BYTES} bytes: {norm}"
        return None, norm, f"Cannot read baseline_file '{norm}': {read_err}"
    assert raw_bytes is not None

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, norm, f"Baseline file '{norm}' is not valid UTF-8: {exc}"

    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
    except _DuplicateKeyError as exc:
        return None, norm, f"Baseline file '{norm}' rejected: {exc}"
    except json.JSONDecodeError as exc:
        return None, norm, f"Baseline file '{norm}' is not valid JSON: {exc}"

    if not isinstance(data, dict):
        return None, norm, f"Baseline file '{norm}' must contain a JSON object."

    val: Any = None
    found = False
    if check_name in data:
        val = data[check_name]
        found = True
    elif isinstance(data.get("checks"), dict) and check_name in data["checks"]:
        val = data["checks"][check_name]
        found = True
    elif "max_violations" in data:
        val = data["max_violations"]
        found = True

    if not found:
        return (
            None,
            norm,
            f"Baseline for check '{check_name}' not found in '{norm}'.",
        )

    if not _is_real_int(val) or val < 0:
        return (
            None,
            norm,
            f"Baseline value for '{check_name}' in '{norm}' must be a non-negative integer.",
        )

    return val, norm, None


def _is_summary_footer_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    return any(p.match(stripped) for p in _SUMMARY_LINE_PATTERNS)


def _count_ratchet_violations(stdout: str, stderr: str, returncode: int) -> int:
    """Count current violations from a ratchet command's output and exit code."""
    stripped_out = (stdout or "").strip()
    if stripped_out.startswith("["):
        try:
            parsed = json.loads(stripped_out)
            if isinstance(parsed, list):
                return len(parsed)
        except json.JSONDecodeError:
            pass

    source = stdout if stripped_out else (stderr or "")
    non_empty = [ln.strip() for ln in source.splitlines() if ln.strip()]
    if not non_empty:
        return 0 if returncode == 0 else 1

    meaningful = [ln for ln in non_empty if not _is_summary_footer_line(ln)]
    if meaningful:
        return len(meaningful)

    return 0 if returncode == 0 else 1


def _resolve_trust_repo_roots(wt_root: Path) -> list[Path]:
    """Return canonical primary repo root (if git repo) and `wt_root` for trust lookup."""
    roots: list[Path] = []
    try:
        primary, _ = worktree_ops.resolve_primary_repo_root(wt_root)
        if primary is not None:
            roots.append(Path(os.path.realpath(primary)))
    except Exception:
        pass
    if wt_root not in roots:
        roots.append(wt_root)
    return roots


def run_ratchet_check(
    worktree_path: str,
    baseline_file: str,
    cmd: str,
    check_name: str = "lint",
    allow_exec: bool = False,
    timeout: int = DEFAULT_RATCHET_TIMEOUT_SEC,
    *,
    trust_store_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run an opt-in ratchet check against a JSON baseline with RCE trust-boundary protection."""
    if not isinstance(check_name, str) or not check_name.strip():
        raise ValueError("check_name must be a non-empty string.")
    if not _is_real_positive_number(timeout):
        raise ValueError("timeout must be a positive finite number.")

    clean_name = check_name.strip()
    if not isinstance(cmd, str) or not cmd.strip():
        return {
            "passed": False,
            "status": "error",
            "check_name": clean_name,
            "command": cmd,
            "error": "Ratchet command must be a non-empty string.",
        }

    raw_wt = str(worktree_path)
    if "\x00" in raw_wt:
        return {
            "passed": False,
            "status": "error",
            "check_name": clean_name,
            "command": cmd,
            "error": "worktree_path must not contain null bytes.",
        }

    try:
        wt_root = Path(os.path.realpath(worktree_path))
    except OSError as exc:
        return {
            "passed": False,
            "status": "error",
            "check_name": clean_name,
            "command": cmd,
            "error": f"Cannot resolve worktree_path: {exc}",
        }
    if not wt_root.is_dir():
        return {
            "passed": False,
            "status": "error",
            "check_name": clean_name,
            "command": cmd,
            "error": f"worktree_path does not exist or is not a directory: {worktree_path}",
        }

    # Trust Boundary: refuse to execute untrusted repo commands when allow_exec=False
    hook_kind = gate_hook_kind(clean_name)
    trust_roots = _resolve_trust_repo_roots(wt_root)
    primary_root = trust_roots[0]
    cmd_sha256 = worktree_ops.compute_hook_sha256(primary_root, hook_kind, cmd)

    if not allow_exec:
        trusted = any(
            worktree_ops.is_hook_trusted(root, hook_kind, cmd, trust_store_path=trust_store_path)
            for root in trust_roots
        )
        if not trusted:
            return {
                "passed": True,
                "status": "skipped_untrusted",
                "check_name": clean_name,
                "command": cmd,
                "command_sha256": cmd_sha256,
                "hook_kind": hook_kind,
                "reason": (
                    f"Command for gate '{clean_name}' is untrusted and allow_exec=False; "
                    "skipping execution to prevent untrusted repo RCE."
                ),
            }

    # Validate and load baseline JSON strictly within worktree_path before executing command
    baseline, norm_baseline, base_err = _load_ratchet_baseline(wt_root, baseline_file, clean_name)
    if base_err is not None or baseline is None:
        return {
            "passed": False,
            "status": "error",
            "check_name": clean_name,
            "command": cmd,
            "baseline_file": norm_baseline or baseline_file,
            "error": base_err or "Invalid baseline file.",
        }

    # Execute command in strictly scrubbed environment
    env = build_gate_env()
    try:
        res = subprocess.run(
            ["bash", "-c", cmd],
            cwd=str(wt_root),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "status": "timeout",
            "check_name": clean_name,
            "command": cmd,
            "baseline_file": norm_baseline,
            "baseline": baseline,
            "error": f"Ratchet check '{clean_name}' timed out after {timeout}s.",
        }
    except OSError as exc:
        return {
            "passed": False,
            "status": "error",
            "check_name": clean_name,
            "command": cmd,
            "baseline_file": norm_baseline,
            "baseline": baseline,
            "error": f"Failed to execute ratchet command: {exc}",
        }

    current = _count_ratchet_violations(res.stdout or "", res.stderr or "", res.returncode)
    passed = current <= baseline
    regression = max(0, current - baseline)
    prune_suggested = current < baseline

    raw_output = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
    output_preview = redact_secrets_in_text(raw_output, max_len=MAX_OUTPUT_PREVIEW_LEN)

    result: dict[str, Any] = {
        "passed": passed,
        "status": "passed" if passed else "failed",
        "check_name": clean_name,
        "command": cmd,
        "baseline_file": norm_baseline,
        "baseline": baseline,
        "current": current,
        "regression": regression,
        "prune_suggested": prune_suggested,
        "returncode": res.returncode,
        "output_preview": output_preview,
    }
    if prune_suggested:
        result["suggested_baseline"] = current
    return result


def run_static_gates(
    worktree_path: str = ".",
    allow_repo_commands: bool = False,
    *,
    trust_store_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run all configured static gates for `worktree_path` based on `.agent-company.json`."""
    try:
        cfg = worktree_ops.load_repo_config(worktree_path)
    except worktree_ops.RepoConfigError as exc:
        return {
            "passed": False,
            "error": f"Invalid repository config: {exc}",
            "secret_scan": None,
            "new_file_line_budget": None,
            "ratchets": [],
        }

    gate_cfg = cfg.get("gate", {})
    secret_scan_enabled = gate_cfg.get("secret_scan", True)
    max_new_file_lines = gate_cfg.get("max_new_file_lines")
    baseline_file = gate_cfg.get("ratchet_baseline_file")
    lint_cmd = gate_cfg.get("lint_command")
    typecheck_cmd = gate_cfg.get("typecheck_command")

    # 1. Secret scan (enabled by default)
    if secret_scan_enabled:
        secret_res: dict[str, Any] = scan_git_diff_secrets(worktree_path)
    else:
        secret_res = {
            "passed": True,
            "skipped": True,
            "findings": [],
            "scanned_files": 0,
            "skipped_files": [],
        }

    # 2. New file line budget (opt-in when positive int)
    line_budget_res: dict[str, Any] | None = None
    if _is_real_int(max_new_file_lines) and max_new_file_lines > 0:
        line_budget_res = check_new_file_line_budget(worktree_path, max_lines=max_new_file_lines)

    # 3. Ratchet checks (opt-in when baseline_file + command are configured)
    ratchets: list[dict[str, Any]] = []
    if isinstance(baseline_file, str) and baseline_file.strip():
        for check_name, cmd in (("lint", lint_cmd), ("typecheck", typecheck_cmd)):
            if isinstance(cmd, str) and cmd.strip():
                ratchets.append(
                    run_ratchet_check(
                        worktree_path,
                        baseline_file,
                        cmd,
                        check_name=check_name,
                        allow_exec=allow_repo_commands,
                        trust_store_path=trust_store_path,
                    )
                )

    secret_ok = bool(secret_res.get("passed"))
    line_ok = line_budget_res is None or bool(line_budget_res.get("passed"))
    ratchets_ok = all(bool(r.get("passed")) for r in ratchets)

    return {
        "passed": secret_ok and line_ok and ratchets_ok,
        "secret_scan": secret_res,
        "new_file_line_budget": line_budget_res,
        "ratchets": ratchets,
    }
