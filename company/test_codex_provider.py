"""Exercise the worker's actual CLI overrides without contacting a model."""
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from lib import codex_provider

ENDPOINT = "http://127.0.0.1:8787/backend-api/codex"
COMPANY = Path(__file__).resolve().parent


def write_provider_config(home: Path) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    config.write_text(
        'model_provider = "openai"\n'
        'developer_instructions = "dispatcher only"\n'
        '[model_providers.huynhhao-server]\n'
        f'base_url = "{ENDPOINT}"\n'
        'wire_api = "responses"\n'
        'requires_openai_auth = true\n'
        'stream_idle_timeout_ms = 1800000\n'
        'http_headers = { extra = "local only" }\n',
        encoding="utf-8",
    )
    return config


def worker_config(cmd):
    return tomllib.loads("\n".join(cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-c"))


class CodexProviderTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = write_provider_config(self.home)

    def test_only_local_provider_fields_survive(self):
        config = worker_config(codex_provider.overrides(self.home))
        self.assertEqual(set(config), {"model_provider", "openai_base_url", "model_providers"})
        self.assertEqual(config["model_provider"], "huynhhao-server")
        self.assertEqual(config["openai_base_url"], ENDPOINT)
        self.assertEqual(config["model_providers"], {"huynhhao-server": {
            "name": "huynhhao-server", "base_url": ENDPOINT, "wire_api": "responses",
            "requires_openai_auth": True, "supports_websockets": False,
            "stream_idle_timeout_ms": 1800000,
        }})

    def test_reject_invalid_provider(self):
        original = self.config.read_text(encoding="utf-8")
        for invalid in ("[", 'model_provider = "openai"', 'model_providers = 1',
                        original.replace(ENDPOINT, "https://example.org"),
                        original.replace("true", "false"), original.replace("responses", "chat"),
                        original.replace("1800000", "true")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "huynhhao-server"):
                self.config.write_text(invalid, encoding="utf-8")
                codex_provider.overrides(self.home)

    def test_crew_blocks_missing_provider_before_codex_launch(self):
        runs = self.home / "runs"
        work = self.home / "work"
        work.mkdir()
        env = {"HOME": str(self.home), "PATH": os.defpath, "CODEX_HOME": str(self.home / "absent"),
               "CREW_COMPANY_DIR": str(COMPANY), "CREW_RUNS_DIR": str(runs), "CREW_QUOTA_LIMIT": "0"}
        run = subprocess.run(
            [sys.executable, str(COMPANY.parent / "bin/crew"), "--engine", "codex", "qa:check",
             "Task ROUTE. Check worker provider."],
            env=env, cwd=work, text=True, capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        failures = [line for line in run.stderr.splitlines() if "failed:" in line]
        self.assertGreaterEqual(len(failures), 2, run.stderr)
        for failure in failures:
            self.assertIn("Cannot load huynhhao-server", failure)
