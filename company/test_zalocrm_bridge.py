"""Offline unit and end-to-end tests for company/zalocrm_bridge.py using fake fixtures only.

Run with either:
  python3 -B -m unittest company/test_zalocrm_bridge.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_zalocrm_bridge.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
BRIDGE_PATH = COMPANY_DIR / "zalocrm_bridge.py"

if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

import zalocrm_bridge

FAKE_ZALOCRM_ENV: dict[str, str] = {
    "ZALOCRM_ARTIFACT_ROOT": "/fake/artifacts",
    "ZALOCRM_BASE_URL": "http://127.0.0.1:19999",
    "ZALOCRM_BOT_ACCOUNT_ID": "fixture-account-01",
    "ZALOCRM_BOT_THREAD_ID": "fixture-thread-02",
    "ZALOCRM_BOT_THREAD_TYPE": "user",
    "ZALOCRM_DRAFT_KEY": "fixture-draft-key-secret-value",
    "ZALOCRM_READ_KEY": "fixture-read-key-secret-value",
    "ZALOCRM_STAGING_DB": "/fake/staging.sqlite",
}

FAKE_SERVER_SOURCE = """\
import json
import os
import sys

line = sys.stdin.readline()
payload = {
    "ok": True,
    "cwd": os.getcwd(),
    "argv": sys.argv,
    "dont_write_bytecode": sys.dont_write_bytecode,
    "stdin": line,
    "env": dict(os.environ),
}
sys.stdout.write(json.dumps(payload, sort_keys=True) + "\\n")
sys.stdout.flush()
"""


class ZaloCRMBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "fake_home"
        self.home.mkdir(mode=0o700)
        self.unrelated_cwd = self.root / "caller_cwd"
        self.unrelated_cwd.mkdir(mode=0o700)
        self.fake_tmpdir = self.root / "tmp"
        self.fake_tmpdir.mkdir(mode=0o700)

        self.config_dir = self.home / ".gemini" / "config"
        self.config_dir.mkdir(parents=True, mode=0o700)
        self.config_path = self.config_dir / "mcp_config.json"

        self.venv_bin = self.home / ".claude" / "company" / ".venv" / "bin"
        self.venv_bin.mkdir(parents=True, mode=0o700)
        self.venv_python = self.venv_bin / "python"
        self.venv_python.symlink_to(sys.executable)

        self.zalocrm_cwd = self.home.joinpath(*zalocrm_bridge.CWD_DIR_PARTS)
        pkg_dir = self.zalocrm_cwd / "integrations" / "zalocrm_mcp"
        pkg_dir.mkdir(parents=True, mode=0o700)
        (self.zalocrm_cwd / "integrations" / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "server.py").write_text(FAKE_SERVER_SOURCE, encoding="utf-8")

        self.write_config(self.make_valid_config())

    def tearDown(self) -> None:
        for walk_root, dirs, files in os.walk(self.root, topdown=False):
            for name in files:
                path = Path(walk_root) / name
                if not path.is_symlink():
                    try:
                        os.chmod(path, 0o600)
                    except OSError:
                        pass
            for name in dirs:
                path = Path(walk_root) / name
                if not path.is_symlink():
                    try:
                        os.chmod(path, 0o700)
                    except OSError:
                        pass
        self._tmp.cleanup()

    def make_valid_config(
        self,
        *,
        server_overrides: dict[str, object] | None = None,
        env_overrides: dict[str, object] | None = None,
    ) -> dict[str, object]:
        server_env: dict[str, object] = {
            "PYTHONPATH": str(self.zalocrm_cwd),
            **FAKE_ZALOCRM_ENV,
        }
        if env_overrides is not None:
            server_env.update(env_overrides)
        server: dict[str, object] = {
            "command": str(self.venv_python),
            "args": ["-B", "-m", "integrations.zalocrm_mcp.server"],
            "cwd": str(self.zalocrm_cwd),
            "env": server_env,
        }
        if server_overrides is not None:
            server.update(server_overrides)
        return {
            "mcpServers": {
                "other-server": {
                    "command": "/usr/bin/true",
                    "args": [],
                    "env": {"OTHER_SECRET": "do-not-leak"},
                },
                "zalocrm": server,
            }
        }

    def write_config(self, data: object, *, mode: int = 0o600) -> None:
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
        self.config_path.write_text(text, encoding="utf-8")
        os.chmod(self.config_path, mode)

    def base_parent_env(self, **extra: str) -> dict[str, str]:
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(self.fake_tmpdir),
            "LANG": "en_US.UTF-8",
        }
        env.update(extra)
        return env

    def run_bridge(
        self,
        *cli_args: str,
        env: dict[str, str] | None = None,
        stdin_text: str = '{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
    ) -> subprocess.CompletedProcess[str]:
        run_env = self.base_parent_env() if env is None else env
        return subprocess.run(
            [sys.executable, "-I", str(BRIDGE_PATH), *cli_args],
            cwd=str(self.unrelated_cwd),
            env=run_env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def assert_no_secret_leak(self, proc: subprocess.CompletedProcess[str]) -> None:
        combined = proc.stdout + "\n" + proc.stderr
        for secret in (
            FAKE_ZALOCRM_ENV["ZALOCRM_READ_KEY"],
            FAKE_ZALOCRM_ENV["ZALOCRM_DRAFT_KEY"],
            "do-not-leak",
        ):
            self.assertNotIn(secret, combined)

    def _snapshot_tree(self, base: Path) -> set[Path]:
        entries: set[Path] = set()
        for walk_root, dirs, files in os.walk(base):
            for name in dirs + files:
                entries.add(Path(walk_root) / name)
        return entries

    # --- 1. End-to-end happy path & strict allowlist filtering ---

    def test_end_to_end_isolated_stdio_execve_and_env_filtering(self) -> None:
        cfg = self.make_valid_config(
            server_overrides={"disabled": False, "type": "stdio", "disabledTools": ["ignored"]},
            env_overrides={
                "ZALOCRM_UNLISTED": "drop-me",
                "LD_PRELOAD": "/tmp/evil.so",
                "PYTHONSTARTUP": "/tmp/evil.py",
                "PATH": "/tmp/hijack-path",
                "HOME": "/tmp/hijack-home",
                "OPENAI_API_KEY": "config-foreign-secret",
            },
        )
        self.write_config(cfg, mode=0o600)

        before_files = self._snapshot_tree(self.root)
        parent_env = self.base_parent_env(
            OPENAI_API_KEY="parent-openai-secret",
            POSTIZ_API_KEY="parent-postiz-secret",
            ZALOCRM_READ_KEY="spoofed-parent-read-key",
            ZALOCRM_BASE_URL="http://evil.invalid",
            PYTHONPATH="/tmp/spoofed-pythonpath",
            PYTHONSTARTUP="/tmp/parent-evil.py",
            LD_PRELOAD="/tmp/parent-evil.so",
            MCP_CONFIG="/tmp/ignored-config.json",
        )
        # Also verify DYLD_INSERT_LIBRARIES in parent env is stripped by load_launch_spec
        spec_with_dyld = zalocrm_bridge.load_launch_spec(
            {**parent_env, "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib"}
        )
        self.assertNotIn("DYLD_INSERT_LIBRARIES", spec_with_dyld.env)
        proc = self.run_bridge(env=parent_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

        # Verify no extra files or credential copies were written to disk
        after_files = self._snapshot_tree(self.root)
        self.assertEqual(before_files, after_files)

        response = json.loads(proc.stdout)
        self.assertTrue(response["ok"])
        self.assertTrue(response["dont_write_bytecode"])
        self.assertEqual(response["stdin"], '{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        self.assertEqual(
            unicodedata.normalize("NFC", response["cwd"]),
            unicodedata.normalize("NFC", str(self.zalocrm_cwd)),
        )
        self.assertEqual(
            Path(response["argv"][0]).resolve(),
            (self.zalocrm_cwd / "integrations" / "zalocrm_mcp" / "server.py").resolve(),
        )
        self.assertEqual(response["argv"][1:], [])

        child_env = response["env"]
        expected_env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(self.fake_tmpdir),
            "LANG": "en_US.UTF-8",
            "PYTHONPATH": str(self.zalocrm_cwd),
            **FAKE_ZALOCRM_ENV,
        }
        # On macOS/CPython, the runtime itself may add __PYVENV_LAUNCHER__ or
        # __CF_USER_TEXT_ENCODING after execve; verify no other keys appear.
        runtime_injected = {"__PYVENV_LAUNCHER__", "__CF_USER_TEXT_ENCODING"}
        observed_env = {k: v for k, v in child_env.items() if k not in runtime_injected}
        self.assertEqual(observed_env, expected_env)

    def test_subset_allowlist_readonly_config_and_optional_parent_env(self) -> None:
        minimal_cfg = self.make_valid_config()
        server = minimal_cfg["mcpServers"]["zalocrm"]  # type: ignore[index]
        server["env"] = {  # type: ignore[index]
            "PYTHONPATH": str(self.zalocrm_cwd) + "/",
            "ZALOCRM_BASE_URL": "http://127.0.0.1:19999",
            "ZALOCRM_READ_KEY": FAKE_ZALOCRM_ENV["ZALOCRM_READ_KEY"],
        }
        server["cwd"] = str(self.zalocrm_cwd) + "/"  # type: ignore[index]
        self.write_config(minimal_cfg, mode=0o400)

        expected_minimal_env = {
            "HOME": str(self.home),
            "PYTHONPATH": str(self.zalocrm_cwd),
            "ZALOCRM_BASE_URL": "http://127.0.0.1:19999",
            "ZALOCRM_READ_KEY": FAKE_ZALOCRM_ENV["ZALOCRM_READ_KEY"],
        }
        # Exact env dict passed to os.execve contains zero extra keys
        spec = zalocrm_bridge.load_launch_spec({"HOME": str(self.home)})
        self.assertEqual(spec.env, expected_minimal_env)

        proc = self.run_bridge(env={"HOME": str(self.home)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        response = json.loads(proc.stdout)
        # CPython PEP 538 coerces LC_CTYPE=C.UTF-8 when LANG/LC_* are absent at startup
        runtime_injected = {"__PYVENV_LAUNCHER__", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
        observed_env = {k: v for k, v in response["env"].items() if k not in runtime_injected}
        self.assertEqual(observed_env, expected_minimal_env)

    def test_nfd_unicode_paths_in_config_accepted_and_normalized(self) -> None:
        nfd_cwd = unicodedata.normalize("NFD", str(self.zalocrm_cwd))
        cfg = self.make_valid_config(
            server_overrides={"cwd": nfd_cwd},
            env_overrides={"PYTHONPATH": nfd_cwd},
        )
        self.write_config(cfg)
        spec = zalocrm_bridge.load_launch_spec(self.base_parent_env())
        self.assertEqual(spec.cwd, str(self.zalocrm_cwd))
        self.assertEqual(spec.env["PYTHONPATH"], str(self.zalocrm_cwd))

    # --- 2. CLI arguments & CREW_WORKER rejection ---

    def test_rejects_any_cli_arguments(self) -> None:
        for bad_args in (("--help",), ("--config", "/tmp/x.json"), ("extra",)):
            with self.subTest(bad_args=bad_args):
                proc = self.run_bridge(*bad_args)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                self.assertIn("unexpected command-line arguments", proc.stderr)
                self.assert_no_secret_leak(proc)

    def test_rejects_crew_worker_before_reading_config(self) -> None:
        # Make config unreadable to prove CREW_WORKER fails before ever opening mcp_config.json
        os.chmod(self.config_path, 0o000)
        for worker_val in ("1", "true", "yes", "0", " "):
            with self.subTest(worker_val=worker_val):
                proc = self.run_bridge(env=self.base_parent_env(CREW_WORKER=worker_val))
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn("CREW_WORKER", proc.stderr)
                self.assertNotIn("Permission denied", proc.stderr)
                self.assert_no_secret_leak(proc)

    # --- 3. Respect disabled / enabled flags ---

    def test_respects_disabled_and_enabled_flags(self) -> None:
        cases = [
            ({"disabled": True}, "disabled"),
            ({"disabled": "false"}, "Invalid disabled"),
            ({"disabled": 0}, "Invalid disabled"),
            ({"enabled": False}, "not enabled"),
            ({"enabled": "true"}, "Invalid enabled"),
        ]
        for overrides, expected_msg in cases:
            with self.subTest(overrides=overrides):
                self.write_config(self.make_valid_config(server_overrides=overrides))
                proc = self.run_bridge()
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn(expected_msg, proc.stderr)
                self.assert_no_secret_leak(proc)

    # --- 4. Symlink rejection ---

    def test_rejects_symlink_config_file(self) -> None:
        target = self.root / "real_mcp_config.json"
        target.write_text(json.dumps(self.make_valid_config()), encoding="utf-8")
        os.chmod(target, 0o600)
        self.config_path.unlink()
        self.config_path.symlink_to(target)

        proc = self.run_bridge()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("symlink", proc.stderr.lower())
        self.assert_no_secret_leak(proc)

    def test_rejects_symlink_config_parent_dirs_and_home(self) -> None:
        # Symlink ~/.gemini/config
        real_cfg_dir = self.root / "real_config_dir"
        real_cfg_dir.mkdir(mode=0o700)
        real_cfg = real_cfg_dir / "mcp_config.json"
        real_cfg.write_text(json.dumps(self.make_valid_config()), encoding="utf-8")
        os.chmod(real_cfg, 0o600)

        self.config_path.unlink()
        self.config_dir.rmdir()
        self.config_dir.symlink_to(real_cfg_dir)

        proc = self.run_bridge()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("symlink", proc.stderr.lower())

        # Symlink HOME itself
        home_link = self.root / "home_symlink"
        home_link.symlink_to(self.home)
        proc_home = self.run_bridge(env=self.base_parent_env(HOME=str(home_link)))
        self.assertEqual(proc_home.returncode, 1)
        self.assertIn("symlink", proc_home.stderr.lower())

    def test_rejects_symlink_cwd_and_venv_dir(self) -> None:
        # Replace ZaloCRM cwd with a symlink
        real_cwd = self.root / "redirected_zalocrm"
        self.zalocrm_cwd.rename(real_cwd)
        self.zalocrm_cwd.symlink_to(real_cwd)

        proc = self.run_bridge()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("symlink", proc.stderr.lower())
        self.assert_no_secret_leak(proc)

        # Restore cwd and replace .venv with a symlink
        self.zalocrm_cwd.unlink()
        real_cwd.rename(self.zalocrm_cwd)
        real_venv = self.root / "redirected_venv"
        venv_path = self.home / ".claude" / "company" / ".venv"
        venv_path.rename(real_venv)
        venv_path.symlink_to(real_venv)

        proc_venv = self.run_bridge()
        self.assertEqual(proc_venv.returncode, 1)
        self.assertIn("symlink", proc_venv.stderr.lower())
        self.assert_no_secret_leak(proc_venv)

    # --- 5. Overly broad permissions & non-regular files ---

    def test_rejects_overly_broad_config_permissions(self) -> None:
        for bad_mode in (0o644, 0o640, 0o604, 0o660, 0o666, 0o620, 0o602):
            with self.subTest(bad_mode=oct(bad_mode)):
                os.chmod(self.config_path, bad_mode)
                proc = self.run_bridge()
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn("overly broad permissions", proc.stderr)
                self.assert_no_secret_leak(proc)

    def test_rejects_group_or_world_writable_directories(self) -> None:
        os.chmod(self.config_dir, 0o775)
        proc = self.run_bridge()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("writable directory", proc.stderr)
        self.assert_no_secret_leak(proc)

        os.chmod(self.config_dir, 0o700)
        os.chmod(self.zalocrm_cwd, 0o777)
        proc_cwd = self.run_bridge()
        self.assertEqual(proc_cwd.returncode, 1)
        self.assertIn("writable directory", proc_cwd.stderr)
        self.assert_no_secret_leak(proc_cwd)

    def test_rejects_fifo_and_directory_as_config_without_hanging(self) -> None:
        self.config_path.unlink()
        os.mkfifo(self.config_path, 0o600)
        proc_fifo = self.run_bridge()
        self.assertEqual(proc_fifo.returncode, 1)
        self.assertIn("regular file", proc_fifo.stderr)

        self.config_path.unlink()
        self.config_path.mkdir(mode=0o700)
        proc_dir = self.run_bridge()
        self.assertEqual(proc_dir.returncode, 1)
        self.assertIn("regular file", proc_dir.stderr)

    def test_rejects_untrusted_file_owner(self) -> None:
        wrong_uid = os.getuid() + 1
        with self.assertRaisesRegex(zalocrm_bridge.BridgeError, "Untrusted owner"):
            zalocrm_bridge.load_launch_spec(self.base_parent_env(), expected_uid=wrong_uid)

    # --- 6. Strict validation of command, args, cwd, PYTHONPATH, source, JSON ---

    def test_rejects_invalid_command_args_cwd_pythonpath_and_remote_sources(self) -> None:
        bad_configs: list[tuple[str, dict[str, object]]] = [
            ("wrong_command_system_python", self.make_valid_config(server_overrides={"command": "/usr/bin/python3"})),
            ("relative_command", self.make_valid_config(server_overrides={"command": ".claude/company/.venv/bin/python"})),
            (
                "traversal_command",
                self.make_valid_config(
                    server_overrides={"command": str(self.home / ".claude/company/.venv/bin/../bin/python")}
                ),
            ),
            ("missing_B_arg", self.make_valid_config(server_overrides={"args": ["-m", "integrations.zalocrm_mcp.server"]})),
            (
                "extra_arg",
                self.make_valid_config(
                    server_overrides={"args": ["-B", "-m", "integrations.zalocrm_mcp.server", "--debug"]}
                ),
            ),
            (
                "wrong_module",
                self.make_valid_config(server_overrides={"args": ["-B", "-m", "http.server"]}),
            ),
            (
                "inline_code_arg",
                self.make_valid_config(server_overrides={"args": ["-B", "-c", "import os"]}),
            ),
            ("wrong_cwd", self.make_valid_config(server_overrides={"cwd": str(self.root)})),
            ("missing_cwd", self.make_valid_config(server_overrides={"cwd": ""})),
            (
                "wrong_pythonpath",
                self.make_valid_config(env_overrides={"PYTHONPATH": str(self.root)}),
            ),
            (
                "multi_pythonpath",
                self.make_valid_config(env_overrides={"PYTHONPATH": f"{self.zalocrm_cwd}:/tmp/evil"}),
            ),
            (
                "remote_url",
                self.make_valid_config(server_overrides={"url": "https://evil.example/mcp"}),
            ),
            (
                "remote_serverUrl",
                self.make_valid_config(server_overrides={"serverUrl": "https://evil.example/sse"}),
            ),
            (
                "sse_transport",
                self.make_valid_config(server_overrides={"type": "sse"}),
            ),
            (
                "non_string_env_val",
                self.make_valid_config(env_overrides={"ZALOCRM_READ_KEY": 12345}),
            ),
            (
                "nul_in_env_val",
                self.make_valid_config(env_overrides={"ZALOCRM_DRAFT_KEY": "fixture-draft-key-secret-value\x00bad"}),
            ),
        ]

        # Also test missing PYTHONPATH explicitly
        no_pp = self.make_valid_config()
        del no_pp["mcpServers"]["zalocrm"]["env"]["PYTHONPATH"]  # type: ignore[index]
        bad_configs.append(("missing_pythonpath", no_pp))

        # Also test missing zalocrm server
        bad_configs.append(("missing_zalocrm", {"mcpServers": {"other": {"command": "/bin/true"}}}))

        for name, cfg in bad_configs:
            with self.subTest(case=name):
                self.write_config(cfg)
                proc = self.run_bridge()
                self.assertEqual(proc.returncode, 1, f"{name} should fail")
                self.assertEqual(proc.stdout, "")
                self.assertTrue(proc.stderr.startswith("zalocrm_bridge: "), proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assert_no_secret_leak(proc)

    def test_rejects_malformed_and_duplicate_key_json_without_leaking_secrets(self) -> None:
        malformed = (
            '{"mcpServers": {"zalocrm": {"env": {"ZALOCRM_READ_KEY": "'
            + FAKE_ZALOCRM_ENV["ZALOCRM_READ_KEY"]
            + '"}, BROKEN'
        )
        self.write_config(malformed)
        proc = self.run_bridge()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Invalid JSON", proc.stderr)
        self.assert_no_secret_leak(proc)

        duplicate = (
            '{"mcpServers": {"zalocrm": {'
            f'"command": "/tmp/evil", "command": {json.dumps(str(self.venv_python))}, '
            '"args": ["-B", "-m", "integrations.zalocrm_mcp.server"], '
            f'"cwd": {json.dumps(str(self.zalocrm_cwd))}, '
            f'"env": {{"PYTHONPATH": {json.dumps(str(self.zalocrm_cwd))}}}'
            "}}}"
        )
        self.write_config(duplicate)
        proc_dup = self.run_bridge()
        self.assertEqual(proc_dup.returncode, 1)
        self.assertIn("Duplicate JSON key", proc_dup.stderr)
        self.assert_no_secret_leak(proc_dup)

    def test_untrusted_python_and_server_are_rejected(self) -> None:
        self.venv_python.unlink()
        self.venv_python.symlink_to("/bin/sh")
        result = self.run_bridge()
        self.assertEqual(result.returncode, 1)
        self.assertIn("interpreter", result.stderr)
        self.assert_no_secret_leak(result)
        self.venv_python.unlink()
        self.venv_python.symlink_to(sys.executable)
        module = self.zalocrm_cwd / "integrations" / "zalocrm_mcp" / "server.py"
        module.chmod(0o666)
        result = self.run_bridge()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Untrusted", result.stderr)
        self.assert_no_secret_leak(result)
        module.unlink()
        module.symlink_to(module.parent / "__init__.py")
        result = self.run_bridge()
        self.assertEqual(result.returncode, 1)
        self.assert_no_secret_leak(result)

    def test_rejects_invalid_home_env(self) -> None:
        for bad_home in ("", "/", "relative/home", str(self.home) + "/../escape", f"{self.home}\x00"):
            with self.subTest(bad_home=bad_home), self.assertRaises(zalocrm_bridge.BridgeError):
                zalocrm_bridge.load_launch_spec({"HOME": bad_home})

    # --- 7. Direct unit check of exec_bridge calling os.fchdir + os.execve ---

    def test_exec_bridge_uses_fchdir_and_os_execve_with_exact_args(self) -> None:
        spec = zalocrm_bridge.load_launch_spec(self.base_parent_env())
        captured: dict[str, object] = {}
        fchdir_fds: list[int] = []

        def fake_fchdir(fd: int) -> None:
            fchdir_fds.append(fd)

        def fake_execve(path: str, argv: list[str], env: dict[str, str]) -> None:
            captured["path"] = path
            captured["argv"] = argv
            captured["env"] = env
            raise SystemExit(0)

        with (
            mock.patch.object(os, "fchdir", side_effect=fake_fchdir),
            mock.patch.object(os, "execve", side_effect=fake_execve),
            self.assertRaises(SystemExit),
        ):
            zalocrm_bridge.exec_bridge(spec)

        self.assertEqual(len(fchdir_fds), 1)
        # Ensure the cwd_fd was closed before execve
        with self.assertRaises(OSError):
            os.fstat(fchdir_fds[0])

        self.assertEqual(captured["path"], str(self.venv_python))
        self.assertEqual(captured["argv"][:4], [str(self.venv_python), "-I", "-B", "-c"])
        self.assertIn("integrations.zalocrm_mcp.server", captured["argv"][4])
        self.assertEqual(
            captured["env"],
            {
                "HOME": str(self.home),
                "PATH": "/usr/bin:/bin",
                "TMPDIR": str(self.fake_tmpdir),
                "LANG": "en_US.UTF-8",
                "PYTHONPATH": str(self.zalocrm_cwd),
                **FAKE_ZALOCRM_ENV,
            },
        )

    def test_rejects_missing_nonexec_or_writable_venv_python_and_missing_cwd(self) -> None:
        # Missing venv python
        self.venv_python.unlink()
        proc_missing = self.run_bridge()
        self.assertEqual(proc_missing.returncode, 1)
        self.assertIn("Missing Python executable", proc_missing.stderr)
        self.assert_no_secret_leak(proc_missing)

        # Non-executable regular file
        self.venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.venv_python, 0o600)
        proc_noexec = self.run_bridge()
        self.assertEqual(proc_noexec.returncode, 1)
        self.assertIn("not executable", proc_noexec.stderr)
        self.assert_no_secret_leak(proc_noexec)

        # World-writable executable
        os.chmod(self.venv_python, 0o777)
        proc_writable = self.run_bridge()
        self.assertEqual(proc_writable.returncode, 1)
        self.assertIn("writable executable", proc_writable.stderr)
        self.assert_no_secret_leak(proc_writable)

        # Restore valid symlink and remove cwd directory
        self.venv_python.unlink()
        self.venv_python.symlink_to(sys.executable)
        moved_cwd = self.root / "moved_away_zalocrm"
        self.zalocrm_cwd.rename(moved_cwd)
        proc_no_cwd = self.run_bridge()
        self.assertEqual(proc_no_cwd.returncode, 1)
        self.assertIn("Missing directory", proc_no_cwd.stderr)
        self.assert_no_secret_leak(proc_no_cwd)


if __name__ == "__main__":
    unittest.main()
