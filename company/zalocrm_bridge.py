"""Stdio bridge from Codex to the local ZaloCRM MCP server.

Intended invocation (no CLI arguments, isolated mode):
    ~/.claude/company/.venv/bin/python -I /abs/path/to/company/zalocrm_bridge.py

At runtime only, this bridge validates and loads the allowlisted `ZALOCRM_*`
configuration from `~/.gemini/config/mcp_config.json` (`mcpServers.zalocrm`) in
memory without printing or copying credentials to disk, then replaces itself via
`os.execve` with the exact local ZaloCRM MCP Python module in its fixed working
directory.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

SERVER_NAME = "zalocrm"

CONFIG_REL_PARTS = (".gemini", "config")
CONFIG_FILENAME = "mcp_config.json"
MAX_CONFIG_BYTES = 1024 * 1024  # 1 MiB ceiling for mcp_config.json

COMMAND_DIR_PARTS = (".claude", "company", ".venv", "bin")
COMMAND_FILENAME = "python"

CWD_DIR_PARTS = (
    "Workspace",
    "Kỹ thuật & Tự động hóa",
    "ZaloCRM Docker",
    "ZaloCRM",
)

EXPECTED_ARGS: tuple[str, ...] = ("-B", "-m", "integrations.zalocrm_mcp.server")

ZALOCRM_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "ZALOCRM_ARTIFACT_ROOT",
        "ZALOCRM_BASE_URL",
        "ZALOCRM_BOT_ACCOUNT_ID",
        "ZALOCRM_BOT_THREAD_ID",
        "ZALOCRM_BOT_THREAD_TYPE",
        "ZALOCRM_DRAFT_KEY",
        "ZALOCRM_READ_KEY",
        "ZALOCRM_STAGING_DB",
    }
)

PARENT_ENV_ALLOWLIST: tuple[str, ...] = ("PATH", "HOME", "TMPDIR", "LANG")

_DISALLOWED_REMOTE_KEYS: frozenset[str] = frozenset(
    {"url", "serverUrl", "httpUrl", "sseUrl", "endpoint", "headers"}
)


class BridgeError(RuntimeError):
    """Raised when configuration, trust boundary, or launch validation fails."""


@dataclass(frozen=True)
class LaunchSpec:
    """Validated process execution parameters for `os.execve`."""

    home: Path
    command: str
    argv: tuple[str, ...]
    cwd: str
    env: dict[str, str]


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BridgeError(f"Duplicate JSON key in {CONFIG_FILENAME}")
        result[key] = value
    return result


def _resolve_home(environ: Mapping[str, str]) -> Path:
    raw_home = environ.get("HOME")
    if type(raw_home) is not str or not raw_home:
        raise BridgeError("HOME environment variable is missing")
    if "\x00" in raw_home or raw_home != raw_home.strip():
        raise BridgeError("Invalid HOME environment variable")
    if not raw_home.startswith("/"):
        raise BridgeError("HOME must be an absolute path")
    normalized = raw_home[:-1] if len(raw_home) > 1 and raw_home.endswith("/") else raw_home
    if normalized == "/" or "//" in normalized:
        raise BridgeError("Invalid HOME environment variable")
    parts = normalized.split("/")
    if "." in parts or ".." in parts:
        raise BridgeError("Invalid HOME environment variable")
    return Path(normalized)


def _expected_command(home: Path) -> str:
    return str(home.joinpath(*COMMAND_DIR_PARTS, COMMAND_FILENAME))


def _expected_cwd(home: Path) -> str:
    return str(home.joinpath(*CWD_DIR_PARTS))


def _validate_exact_path(
    raw: Any,
    expected: str,
    *,
    label: str,
    allow_trailing_slash: bool = False,
) -> str:
    if type(raw) is not str or not raw:
        raise BridgeError(f"Missing or invalid {label} in {SERVER_NAME} config")
    if "\x00" in raw or raw != raw.strip():
        raise BridgeError(f"Invalid {label} in {SERVER_NAME} config")
    if not raw.startswith("/"):
        raise BridgeError(f"{label} must be an absolute path")
    candidate = raw[:-1] if (allow_trailing_slash and len(raw) > 1 and raw.endswith("/")) else raw
    if "//" in candidate:
        raise BridgeError(f"Invalid {label} in {SERVER_NAME} config")
    segments = candidate.split("/")
    if "." in segments or ".." in segments:
        raise BridgeError(f"Invalid {label} in {SERVER_NAME} config")
    if _nfc(candidate) != _nfc(expected):
        raise BridgeError(f"Unexpected {label} in {SERVER_NAME} config")
    return expected


def _open_trusted_dir(
    name: str,
    *,
    dir_fd: int | None,
    label: str,
    expected_uid: int,
) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise BridgeError(f"Refusing symlink directory for {label}") from None
        if exc.errno == errno.ENOTDIR:
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    raise BridgeError(f"Refusing symlink directory for {label}") from None
            except OSError:
                pass
            raise BridgeError(f"Expected directory for {label}") from None
        if exc.errno == errno.ENOENT:
            raise BridgeError(f"Missing directory for {label}") from None
        raise BridgeError(
            f"Cannot open directory for {label}: {exc.strerror or type(exc).__name__}"
        ) from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise BridgeError(f"Expected directory for {label}")
        if st.st_uid != expected_uid:
            raise BridgeError(f"Untrusted owner for {label}")
        if stat.S_IMODE(st.st_mode) & 0o022:
            raise BridgeError(f"Refusing group/world-writable directory for {label}")
    except Exception:
        os.close(fd)
        raise
    return fd


def _walk_trusted_dirs(
    home: Path,
    rel_parts: tuple[str, ...],
    *,
    expected_uid: int,
) -> int:
    """Open `home / rel_parts` step-by-step without following symlinks; caller closes returned fd."""
    cur_fd = _open_trusted_dir(str(home), dir_fd=None, label="HOME", expected_uid=expected_uid)
    traversed = "~"
    try:
        for part in rel_parts:
            traversed = f"{traversed}/{part}"
            next_fd = _open_trusted_dir(
                part,
                dir_fd=cur_fd,
                label=traversed,
                expected_uid=expected_uid,
            )
            os.close(cur_fd)
            cur_fd = next_fd
    except Exception:
        os.close(cur_fd)
        raise
    return cur_fd


def _read_mcp_config(home: Path, *, expected_uid: int) -> dict[str, Any]:
    """Read `~/.gemini/config/mcp_config.json` in memory with strict symlink/mode/owner checks."""
    config_label = f"~/.gemini/config/{CONFIG_FILENAME}"
    config_dir_fd = _walk_trusted_dirs(home, CONFIG_REL_PARTS, expected_uid=expected_uid)
    file_fd = -1
    try:
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        try:
            file_fd = os.open(CONFIG_FILENAME, flags, dir_fd=config_dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise BridgeError(f"Refusing symlink config file {config_label}") from None
            if exc.errno == errno.ENOENT:
                raise BridgeError(f"Missing config file {config_label}") from None
            raise BridgeError(
                f"Cannot open {config_label}: {exc.strerror or type(exc).__name__}"
            ) from None

        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise BridgeError(f"Config file {config_label} must be a regular file")
        if st.st_uid != expected_uid:
            raise BridgeError(f"Untrusted owner for {config_label}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o7077:
            raise BridgeError(
                f"Refusing overly broad permissions ({mode:04o}) on {config_label}; require chmod 600"
            )
        if st.st_size > MAX_CONFIG_BYTES:
            raise BridgeError(f"Config file {config_label} exceeds size limit")

        with os.fdopen(file_fd, "rb") as stream:
            file_fd = -1  # Ownership transferred to stream
            raw_bytes = stream.read(MAX_CONFIG_BYTES + 1)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(config_dir_fd)

    if len(raw_bytes) > MAX_CONFIG_BYTES:
        raise BridgeError(f"Config file {config_label} exceeds size limit")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise BridgeError(f"Config file {config_label} is not valid UTF-8") from None

    try:
        parsed = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise BridgeError(
            f"Invalid JSON in {config_label} at line {exc.lineno}, column {exc.colno}"
        ) from None

    if not isinstance(parsed, dict):
        raise BridgeError(f"Top-level JSON in {config_label} must be an object")
    return parsed


def _validate_command_target(home: Path, *, expected_uid: int) -> None:
    """Validate `~/.claude/company/.venv/bin/python` without dereferencing the venv symlink on exec."""
    bin_fd = _walk_trusted_dirs(home, COMMAND_DIR_PARTS, expected_uid=expected_uid)
    command_label = "~/.claude/company/.venv/bin/python"
    try:
        try:
            lst = os.stat(COMMAND_FILENAME, dir_fd=bin_fd, follow_symlinks=False)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise BridgeError(f"Missing Python executable {command_label}") from None
            raise BridgeError(
                f"Cannot stat {command_label}: {exc.strerror or type(exc).__name__}"
            ) from None

        if lst.st_uid != expected_uid:
            raise BridgeError(f"Untrusted owner for {command_label}")

        try:
            st = os.stat(COMMAND_FILENAME, dir_fd=bin_fd, follow_symlinks=True)
        except OSError as exc:
            raise BridgeError(
                f"Cannot resolve Python executable {command_label}: {exc.strerror or type(exc).__name__}"
            ) from None

        if not stat.S_ISREG(st.st_mode):
            raise BridgeError(f"{command_label} must resolve to a regular executable file")
        if stat.S_IMODE(st.st_mode) & 0o022:
            raise BridgeError(f"Refusing group/world-writable executable {command_label}")
    finally:
        os.close(bin_fd)

    command_path = _expected_command(home)
    if not os.access(command_path, os.X_OK):
        raise BridgeError(f"Python executable {command_label} is not executable")


    resolved = Path(command_path).resolve(strict=True)
    for directory in resolved.parents:
        info = directory.lstat()
        if info.st_uid not in {0, expected_uid} or info.st_mode & 0o022:
            raise BridgeError("Untrusted Python interpreter directory")
    if st.st_uid not in {0, expected_uid} or not os.path.samestat(st, os.stat(sys.executable)):
        raise BridgeError("Expected the same trusted Python interpreter as the isolated bridge")


def _check_server_files(cwd_fd: int, uid: int) -> None:
    """Only load the private local app, never a symlinked or missing package."""
    parent = os.dup(cwd_fd)
    try:
        for package in ("integrations", "zalocrm_mcp"):
            child = _open_trusted_dir(package, dir_fd=parent, label=package, expected_uid=uid)
            os.close(parent)
            parent = child
            names = ("__init__.py", "server.py") if package == "zalocrm_mcp" else ("__init__.py",)
            for name in names:
                try:
                    meta = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    raise BridgeError("Missing local ZaloCRM module") from None
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid or meta.st_mode & 0o022):
                    raise BridgeError("Untrusted local ZaloCRM module")
    finally:
        os.close(parent)


def _extract_server_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        raise BridgeError("mcp_config.json is missing a valid mcpServers object")
    server = servers.get(SERVER_NAME)
    if not isinstance(server, dict):
        raise BridgeError(f"mcp_config.json is missing mcpServers.{SERVER_NAME}")

    if "disabled" in server:
        disabled = server["disabled"]
        if type(disabled) is not bool:
            raise BridgeError(f"Invalid disabled flag in mcpServers.{SERVER_NAME}")
        if disabled:
            raise BridgeError(f"MCP server {SERVER_NAME} is disabled in mcp_config.json")

    if "enabled" in server:
        enabled = server["enabled"]
        if type(enabled) is not bool:
            raise BridgeError(f"Invalid enabled flag in mcpServers.{SERVER_NAME}")
        if not enabled:
            raise BridgeError(f"MCP server {SERVER_NAME} is not enabled in mcp_config.json")

    for remote_key in _DISALLOWED_REMOTE_KEYS:
        if remote_key in server:
            raise BridgeError(
                f"Refusing remote/non-stdio key {remote_key!r} in mcpServers.{SERVER_NAME}"
            )

    for transport_key in ("type", "transport"):
        if transport_key in server:
            transport_val = server[transport_key]
            if transport_val != "stdio":
                raise BridgeError(
                    f"Refusing unsupported {transport_key} in mcpServers.{SERVER_NAME}"
                )

    return server


def load_launch_spec(
    environ: Mapping[str, str] | None = None,
    *,
    expected_uid: int | None = None,
) -> LaunchSpec:
    """Validate runtime environment and mcp_config.json, returning a sanitized LaunchSpec."""
    env_map = os.environ if environ is None else environ
    if env_map.get("CREW_WORKER"):
        raise BridgeError("Refusing to launch ZaloCRM MCP bridge inside a crew worker (CREW_WORKER)")

    home = _resolve_home(env_map)
    uid = os.getuid() if expected_uid is None else expected_uid

    config = _read_mcp_config(home, expected_uid=uid)
    server = _extract_server_config(config)

    expected_cmd = _expected_command(home)
    expected_cwd = _expected_cwd(home)

    command = _validate_exact_path(
        server.get("command"),
        expected_cmd,
        label="command",
        allow_trailing_slash=False,
    )

    raw_args = server.get("args")
    if (
        not isinstance(raw_args, list)
        or not all(type(item) is str for item in raw_args)
        or tuple(raw_args) != EXPECTED_ARGS
    ):
        raise BridgeError(f"Unexpected args in mcpServers.{SERVER_NAME}")

    cwd = _validate_exact_path(
        server.get("cwd"),
        expected_cwd,
        label="cwd",
        allow_trailing_slash=True,
    )

    raw_server_env = server.get("env")
    if not isinstance(raw_server_env, dict):
        raise BridgeError(f"Missing or invalid env object in mcpServers.{SERVER_NAME}")

    for key in raw_server_env:
        if type(key) is not str or not key or "\x00" in key:
            raise BridgeError(f"Invalid env key in mcpServers.{SERVER_NAME}")

    pythonpath = _validate_exact_path(
        raw_server_env.get("PYTHONPATH"),
        expected_cwd,
        label="PYTHONPATH",
        allow_trailing_slash=True,
    )

    child_env: dict[str, str] = {}
    for parent_key in PARENT_ENV_ALLOWLIST:
        if parent_key == "HOME":
            child_env["HOME"] = str(home)
            continue
        if parent_key in env_map:
            parent_val = env_map[parent_key]
            if type(parent_val) is not str or "\x00" in parent_val:
                raise BridgeError(f"Invalid {parent_key} environment variable")
            child_env[parent_key] = parent_val

    child_env["PYTHONPATH"] = pythonpath

    for key in sorted(ZALOCRM_ENV_ALLOWLIST):
        if key not in raw_server_env:
            continue
        val = raw_server_env[key]
        if type(val) is not str or "\x00" in val:
            raise BridgeError(f"Invalid value for {key} in mcpServers.{SERVER_NAME}")
        child_env[key] = val

    return LaunchSpec(
        home=home,
        command=command,
        argv=(command, *EXPECTED_ARGS),
        cwd=cwd,
        env=child_env,
    )


def exec_bridge(spec: LaunchSpec, *, expected_uid: int | None = None) -> NoReturn:
    """Verify target executable and cwd, chdir safely, and execve the ZaloCRM MCP module."""
    uid = os.getuid() if expected_uid is None else expected_uid
    _validate_command_target(spec.home, expected_uid=uid)
    cwd_fd = _walk_trusted_dirs(spec.home, CWD_DIR_PARTS, expected_uid=uid)
    try:
        _check_server_files(cwd_fd, uid)
        os.fchdir(cwd_fd)
    finally:
        os.close(cwd_fd)
    # Isolated startup ignores user site-packages, PYTHONPATH and cwd until
    # after initialization. Add only the application directory verified above.
    bootstrap = (
        "import os,runpy,sys; sys.path.insert(0,os.getcwd()); "
        "runpy.run_module('integrations.zalocrm_mcp.server',run_name='__main__',alter_sys=True)"
    )
    os.execve(spec.command, [spec.command, "-I", "-B", "-c", bootstrap], dict(spec.env))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        sys.stderr.write("zalocrm_bridge: unexpected command-line arguments\n")
        return 2
    try:
        spec = load_launch_spec()
        exec_bridge(spec)
    except BridgeError as exc:
        sys.stderr.write(f"zalocrm_bridge: {exc}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(
            f"zalocrm_bridge: execution failed: {exc.strerror or type(exc).__name__}\n"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
