"""Unit and integration tests for company/lib/gate_checks.py.

Run with either:
  python3 -B -m unittest company/test_gate_checks.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_gate_checks.py
"""

from __future__ import annotations

import json
import os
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

from lib import gate_checks, worktree_ops  # noqa: E402


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo: Path, *, commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    if commit:
        (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-q", "-m", "initial commit")


class TestScanGitDiffSecrets(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.repo = self.tmp / "repo"

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_clean_repo_and_clean_changes_pass(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "README.md").write_text("# Test Repo\nAdded clean line.\n", encoding="utf-8")
        (self.repo / "notes.txt").write_text("Hello world\nNothing sensitive here.\n", encoding="utf-8")

        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res["passed"])
        self.assertEqual(res["findings"], [])
        self.assertEqual(res["scanned_files"], 2)
        self.assertEqual(res["skipped_files"], [])

    def test_existing_committed_secret_ignored_on_unrelated_edit_and_deletion(self) -> None:
        _init_git_repo(self.repo)
        old_secret = "sk-proj-OldCommittedSecret1234567890"
        (self.repo / "legacy.py").write_text(
            f'OLD = "{old_secret}"\nKEEP = "hello"\n',
            encoding="utf-8",
        )
        _git(self.repo, "add", "legacy.py")
        _git(self.repo, "commit", "-q", "-m", "add legacy")

        # 1. Add an unrelated clean line without touching the old secret line
        (self.repo / "legacy.py").write_text(
            f'OLD = "{old_secret}"\nKEEP = "hello"\nNEW_CLEAN = 42\n',
            encoding="utf-8",
        )
        res_edit = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res_edit["passed"], msg=f"Unexpected findings: {res_edit}")
        self.assertEqual(res_edit["findings"], [])

        # 2. Delete the old secret line (should also pass)
        (self.repo / "legacy.py").write_text('KEEP = "hello"\n', encoding="utf-8")
        res_del = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res_del["passed"], msg=f"Unexpected findings: {res_del}")
        self.assertEqual(res_del["findings"], [])

    def test_detects_all_secret_patterns_and_never_leaks_raw_values(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.repo, "add", "app.py")
        _git(self.repo, "commit", "-q", "-m", "add app")

        raw_secrets = [
            "sk-proj-9876543210abcdefABCDEF12",
            "AIzaSyD1234567890abcdefGHIJKLMNOPQRST",
            "ghp_1234567890abcdefABCDEF123456",
            "github_pat_11ABCDEF0123456789_xyz9876543210",
            "xoxb-1234567890-abcdef123456",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_realtok",
            "prod_super_secret_pw_998877",
            "hdr_live_apikey_5544332211",
        ]

        # Modify tracked file with multiple secret types
        (self.repo / "app.py").write_text(
            "\n".join(
                [
                    "x = 1",
                    f'OPENAI = "{raw_secrets[0]}"',
                    f'GOOGLE = "{raw_secrets[1]}"',
                    f'GH = "{raw_secrets[2]}"',
                    f'GHPAT = "{raw_secrets[3]}"',
                    f'SLACK = "{raw_secrets[4]}"',
                    "-----BEGIN RSA PRIVATE KEY-----",
                    f'AUTH = "Bearer {raw_secrets[5]}"',
                    f'DB_PASSWORD = "{raw_secrets[6]}"',
                    f'headers = {{"x-api-key": "{raw_secrets[7]}"}}',
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res["passed"])
        rules_found = {f["rule"] for f in res["findings"]}
        expected_rules = {
            "api_key_sk",
            "api_key_google",
            "github_token",
            "github_pat",
            "slack_token",
            "private_key",
            "bearer_token",
            "secret_assignment",
        }
        self.assertTrue(
            expected_rules.issubset(rules_found),
            msg=f"Missing rules: {expected_rules - rules_found}; got {rules_found}",
        )

        # Verify line numbers and schema
        for finding in res["findings"]:
            self.assertEqual(finding["file"], "app.py")
            self.assertIsInstance(finding["line"], int)
            self.assertGreater(finding["line"], 1)
            self.assertIn("[REDACTED]", finding["preview"])

        # Critical security invariant: NO raw secret value may appear anywhere in output!
        serialized = json.dumps(res)
        for secret in raw_secrets:
            self.assertNotIn(secret, serialized, msg=f"Raw secret leaked in output: {secret}")
        self.assertNotIn("BEGIN RSA PRIVATE KEY", serialized)

    def test_ignores_placeholders_redacted_and_code_references(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "config_example.py").write_text(
            "\n".join(
                [
                    'API_KEY = "[REDACTED]"',
                    'API_SECRET = "[REDACTED:secret]"',
                    'DB_PASSWORD = "changeme"',
                    'MY_API_KEY = "your_api_key"',
                    'SERVICE_TOKEN = "example_token_123"',
                    'OTHER_SECRET = "placeholder_value"',
                    'HEADER_AUTH = "Bearer [REDACTED]"',
                    'HEADER_AUTH_2 = "Bearer your_token_here_12345"',
                    'ENV_KEY = "${MY_API_KEY}"',
                    'MASKED_PASSWORD = "************"',
                    "RUNTIME_API_KEY = os.environ.get('API_KEY')",
                    "RUNTIME_TOKEN = process.env.SERVICE_TOKEN",
                    'headers = {"x-api-key": "your-api-key"}',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res["passed"], msg=f"False positive findings: {res['findings']}")
        self.assertEqual(res["findings"], [])

    def test_sensitive_filenames_detected_and_env_templates_allowed(self) -> None:
        _init_git_repo(self.repo)
        # Allowed templates with placeholder content
        for tpl in (".env.example", ".env.sample", ".env.template"):
            (self.repo / tpl).write_text('API_KEY="your_api_key"\n', encoding="utf-8")

        res_ok = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res_ok["passed"], msg=f"Templates should pass: {res_ok}")

        # Sensitive files (including empty staged .env)
        sensitive_files = [
            ".env",
            ".env.local",
            ".env.production",
            "postiz.env",
            "keys.json",
            "certs/server.pem",
            "certs/tls.key",
            "ssh/id_rsa",
            "ssh/id_ed25519",
        ]
        for rel in sensitive_files:
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")
        # Stage empty .env explicitly to verify staged empty file detection
        _git(self.repo, "add", ".env")

        res_bad = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res_bad["passed"])
        flagged_files = {f["file"] for f in res_bad["findings"]}
        for rel in sensitive_files:
            self.assertIn(rel, flagged_files, msg=f"Expected sensitive file '{rel}' to be flagged")

    def test_fresh_git_init_without_head_commit(self) -> None:
        _init_git_repo(self.repo, commit=False)

        # Clean unborn repo passes
        (self.repo / "hello.py").write_text("print('hi')\n", encoding="utf-8")
        _git(self.repo, "add", "hello.py")
        res_clean = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res_clean["passed"], msg=f"Clean unborn repo failed: {res_clean}")

        # Add staged secret, unstaged edit on staged file, and untracked secret
        staged_tok = "sk-live-StagedUnbornSecret12345678"
        unstaged_tok = "ghp_UnstagedUnbornSecret1234567890"
        untracked_tok = "AIzaSyUnbornUntrackedSecret12345678901"

        (self.repo / "staged.py").write_text(f'A = "{staged_tok}"\n', encoding="utf-8")
        _git(self.repo, "add", "staged.py")
        (self.repo / "staged.py").write_text(
            f'A = "{staged_tok}"\nB = "{unstaged_tok}"\n',
            encoding="utf-8",
        )
        (self.repo / "untracked.py").write_text(f'C = "{untracked_tok}"\n', encoding="utf-8")

        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res["passed"])
        rules = {(f["file"], f["rule"]) for f in res["findings"]}
        self.assertIn(("staged.py", "api_key_sk"), rules)
        self.assertIn(("staged.py", "github_token"), rules)
        self.assertIn(("untracked.py", "api_key_google"), rules)

        serialized = json.dumps(res)
        for tok in (staged_tok, unstaged_tok, untracked_tok):
            self.assertNotIn(tok, serialized)

    def test_skips_binary_symlink_oversized_and_gitignored_files(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text("ignored.env\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-q", "-m", "add gitignore")

        # 1. Gitignored secret file -> ignored
        (self.repo / "ignored.env").write_text(
            'API_KEY="sk-live-IgnoredSecret123456789012"\n',
            encoding="utf-8",
        )

        # 2. Binary untracked file containing NUL in first 8 KiB
        (self.repo / "blob.bin").write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00sk-live-BinaryBlobSecret1234567890"
        )

        # 3. Symlink untracked file pointing outside repo to a file with a secret
        outside_secret = self.tmp / "outside_secret.txt"
        outside_secret.write_text('KEY = "sk-live-OutsideSymlinkSecret123456"\n', encoding="utf-8")
        os.symlink(str(outside_secret), str(self.repo / "link_out.txt"))

        # 4. Oversized untracked file (> max_file_bytes)
        (self.repo / "huge.txt").write_text(
            "a" * 512 + '\nKEY = "sk-live-HugeFileSecret123456789012"\n',
            encoding="utf-8",
        )

        res = gate_checks.scan_git_diff_secrets(str(self.repo), max_file_bytes=256)
        self.assertTrue(res["passed"], msg=f"Skipped files should not fail: {res}")
        self.assertEqual(res["findings"], [])
        skipped_map = {item["file"]: item["reason"] for item in res["skipped_files"]}
        self.assertEqual(skipped_map.get("blob.bin"), "binary")
        self.assertEqual(skipped_map.get("link_out.txt"), "symlink")
        self.assertEqual(skipped_map.get("huge.txt"), "exceeds_max_bytes")

    def test_added_line_starting_with_plus_plus_inside_hunk(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "notes.md").write_text("start\n", encoding="utf-8")
        _git(self.repo, "add", "notes.md")
        _git(self.repo, "commit", "-q", "-m", "add notes")

        tok = "sk-proj-PlusPlusLineSecret1234567890"
        (self.repo / "notes.md").write_text(f"start\n++ {tok}\n", encoding="utf-8")

        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res["passed"])
        self.assertEqual(len(res["findings"]), 1)
        self.assertEqual(res["findings"][0]["line"], 2)
        self.assertNotIn(tok, json.dumps(res))

    def test_non_git_directory_fails_closed(self) -> None:
        non_git = self.tmp / "plain_dir"
        non_git.mkdir()
        res = gate_checks.scan_git_diff_secrets(str(non_git))
        self.assertFalse(res["passed"])
        self.assertIn("error", res)

    def test_redos_linear_performance(self) -> None:
        adversarial_lines = [
            "-----BEGIN " * 5000,
            "API_KEY=" + "a" * 50_000,
            "Bearer " + " " * 50_000 + "abc",
            "x-api-key:" + "\t" * 20_000 + "changeme",
        ]
        t0 = time.monotonic()
        for line in adversarial_lines:
            gate_checks._scan_line_for_secrets(line)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0, msg=f"ReDoS regression: took {elapsed:.2f}s")

    def test_yaml_scalar_is_detected_in_tracked_and_untracked_additions(self) -> None:
        _init_git_repo(self.repo)
        tracked = self.repo / "tracked.yml"
        tracked.write_text("service: demo\n", encoding="utf-8")
        _git(self.repo, "add", tracked.name)
        _git(self.repo, "commit", "-qm", "Track service configuration")

        scalar = "  api_key: >- # continued secret\n    synthetic-line-one\n    synthetic-line-two\n"
        tracked.write_text("service: demo\nsecrets:\n" + scalar, encoding="utf-8")
        (self.repo / "untracked.yml").write_text("secrets:\n" + scalar, encoding="utf-8")

        result = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(result["passed"])
        self.assertEqual(
            {(item["file"], item["line"], item["rule"]) for item in result["findings"]},
            {("tracked.yml", 3, "secret_assignment"), ("untracked.yml", 2, "secret_assignment")},
        )
        self.assertNotIn("synthetic-line", json.dumps(result))

    def test_git_diff_flags_new_value_under_unchanged_yaml_secret_header(self) -> None:
        _init_git_repo(self.repo)
        path = self.repo / "settings.yml"
        path.write_text("api_key: |\n  changeme\n", encoding="utf-8")
        _git(self.repo, "add", path.name)
        _git(self.repo, "commit", "-qm", "Track settings template")
        self.assertTrue(gate_checks.scan_git_diff_secrets(str(self.repo))["passed"])

        value = "synthetic-config-value-123"
        path.write_text(f"api_key: |\n  {value}\n", encoding="utf-8")
        result = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(result["passed"], result)
        self.assertEqual(result["findings"], [
            {"file": path.name, "line": 2, "rule": "secret_assignment", "preview": "[REDACTED]"},
        ])
        self.assertNotIn(value, json.dumps(result))

    def test_yaml_context_applies_to_added_body_lines_only(self) -> None:
        _init_git_repo(self.repo)
        path = self.repo / "service settings.YAML"
        (self.repo / ".gitattributes").write_text("*.YAML text eol=crlf\n", encoding="utf-8")
        initial = (
            'service:\n  "client_secret": >- # folded\n    committed value\n'
            '    replace first\n\n    keep this\n    replace second\n'
            '  description: |\n    old description\n'
        )
        path.write_text(initial, encoding="utf-8", newline="\r\n")
        _git(self.repo, "add", ".gitattributes", path.name)
        _git(self.repo, "commit", "-qm", "Track folded settings")
        path.write_text(
            initial.replace("replace first", "first new value")
            .replace("replace second", "  second new value")
            .replace("old description", "new description"),
            encoding="utf-8",
            newline="\r\n",
        )

        result = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertEqual(result["findings"], [
            {"file": path.name, "line": line, "rule": "secret_assignment", "preview": "[REDACTED]"}
            for line in (4, 7)
        ])


class TestCheckNewFileLineBudget(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.repo = self.tmp / "repo"

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_ignores_existing_large_modified_files(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "existing.py").write_text("x = 1\n" * 600, encoding="utf-8")
        _git(self.repo, "add", "existing.py")
        _git(self.repo, "commit", "-q", "-m", "add large existing file")

        # Modify existing file to make it even larger
        (self.repo / "existing.py").write_text("x = 2\n" * 650, encoding="utf-8")

        res = gate_checks.check_new_file_line_budget(str(self.repo), max_lines=50)
        self.assertTrue(res["passed"])
        self.assertEqual(res["checked_files"], 0)
        self.assertEqual(res["violations"], [])

    def test_flags_new_staged_and_untracked_files_including_nested_dirs(self) -> None:
        _init_git_repo(self.repo)
        nested = self.repo / "pkg" / "deep" / "big_untracked.py"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("line\n" * 12, encoding="utf-8")

        staged = self.repo / "big_staged.py"
        staged.write_text("line\n" * 15, encoding="utf-8")
        _git(self.repo, "add", "big_staged.py")

        small = self.repo / "small.py"
        small.write_text("line\n" * 10, encoding="utf-8")  # exactly at budget

        res = gate_checks.check_new_file_line_budget(str(self.repo), max_lines=10)
        self.assertFalse(res["passed"])
        self.assertEqual(res["checked_files"], 3)
        by_file = {v["file"]: v for v in res["violations"]}
        self.assertEqual(set(by_file.keys()), {"pkg/deep/big_untracked.py", "big_staged.py"})
        self.assertEqual(by_file["pkg/deep/big_untracked.py"]["lines"], 12)
        self.assertEqual(by_file["pkg/deep/big_untracked.py"]["excess"], 2)
        self.assertEqual(by_file["big_staged.py"]["lines"], 15)
        self.assertEqual(by_file["big_staged.py"]["excess"], 5)

    def test_skips_binary_symlink_and_gitignored_new_files(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / ".gitignore").write_text("ignored_big.txt\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-q", "-m", "gitignore")

        (self.repo / "ignored_big.txt").write_text("a\n" * 1000, encoding="utf-8")
        (self.repo / "img.bin").write_bytes(b"\x00" + b"a\n" * 1000)

        outside_big = self.tmp / "outside_big.txt"
        outside_big.write_text("a\n" * 1000, encoding="utf-8")
        os.symlink(str(outside_big), str(self.repo / "linked_big.txt"))

        res = gate_checks.check_new_file_line_budget(str(self.repo), max_lines=10)
        self.assertTrue(res["passed"])
        self.assertEqual(res["checked_files"], 0)
        skipped_map = {s["file"]: s["reason"] for s in res["skipped_files"]}
        self.assertEqual(skipped_map.get("img.bin"), "binary")
        self.assertEqual(skipped_map.get("linked_big.txt"), "symlink")

    def test_handles_renamed_files_in_porcelain_z_cleanly(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "old_large.py").write_text("a\n" * 50, encoding="utf-8")
        _git(self.repo, "add", "old_large.py")
        _git(self.repo, "commit", "-q", "-m", "add old_large")

        _git(self.repo, "mv", "old_large.py", "renamed_large.py")
        (self.repo / "truly_new.py").write_text("b\n" * 12, encoding="utf-8")

        res = gate_checks.check_new_file_line_budget(str(self.repo), max_lines=10)
        self.assertFalse(res["passed"])
        self.assertEqual(res["checked_files"], 1)
        self.assertEqual([v["file"] for v in res["violations"]], ["truly_new.py"])

    def test_line_counting_no_trailing_newline_and_invalid_max_lines(self) -> None:
        _init_git_repo(self.repo)
        (self.repo / "no_nl.txt").write_text("1\n2\n3", encoding="utf-8")
        res_ok = gate_checks.check_new_file_line_budget(str(self.repo), max_lines=3)
        self.assertTrue(res_ok["passed"])

        res_fail = gate_checks.check_new_file_line_budget(str(self.repo), max_lines=2)
        self.assertFalse(res_fail["passed"])
        self.assertEqual(res_fail["violations"][0]["lines"], 3)

        for bad in (0, -1, True, False):
            with self.assertRaises(ValueError):
                gate_checks.check_new_file_line_budget(str(self.repo), max_lines=bad)  # type: ignore[arg-type]


class TestRunRatchetCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.repo = self.tmp / "repo"
        self.trust_store = self.tmp / "state" / "trusted_hooks.json"
        _init_git_repo(self.repo)

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_untrusted_command_never_executes_when_allow_exec_false(self) -> None:
        (self.repo / "baseline.json").write_text('{"lint": 0}\n', encoding="utf-8")
        marker = self.repo / "PWNED_RCE_MARKER"
        cmd = f"touch {marker} && echo '[]'"

        res = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            cmd,
            check_name="lint",
            allow_exec=False,
            trust_store_path=self.trust_store,
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["status"], "skipped_untrusted")
        self.assertEqual(res["check_name"], "lint")
        self.assertEqual(res["command"], cmd)
        self.assertIn("reason", res)
        self.assertFalse(marker.exists(), msg="RCE: untrusted command was executed!")

    def test_trusted_command_executes_when_allow_exec_false_and_blocks_mutation(self) -> None:
        (self.repo / "baseline.json").write_text('{"lint": 2}\n', encoding="utf-8")
        cmd = 'echo \'[{"code": "F401"}]\''
        worktree_ops.trust_hook(
            self.repo,
            gate_checks.gate_hook_kind("lint"),
            cmd,
            trust_store_path=self.trust_store,
        )

        res = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            cmd,
            check_name="lint",
            allow_exec=False,
            trust_store_path=self.trust_store,
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["current"], 1)
        self.assertTrue(res["prune_suggested"])

        # Mutated command must NOT execute even though another lint command was trusted
        marker = self.repo / "MUTATED_PWN"
        mutated_cmd = f"touch {marker} && {cmd}"
        res_mut = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            mutated_cmd,
            check_name="lint",
            allow_exec=False,
            trust_store_path=self.trust_store,
        )
        self.assertEqual(res_mut["status"], "skipped_untrusted")
        self.assertFalse(marker.exists())

    def test_scrubs_sensitive_environment_variables_during_execution(self) -> None:
        (self.repo / "baseline.json").write_text('{"lint": 0}\n', encoding="utf-8")
        dump_file = self.repo / "env_keys.txt"
        cmd = f"env > {dump_file}"

        injected = {
            "POSTIZ_API_KEY": "secret-postiz",
            "OPENAI_API_KEY": "sk-proj-secret1234567890",
            "MY_CUSTOM_SECRET": "topsecret",
            "SERVICE_TOKEN": "tok-12345",
            "DB_PASSWORD": "pw-12345",
            "SSH_AUTH_SOCK": "/tmp/fake-ssh.sock",
        }
        with mock.patch.dict(os.environ, injected, clear=False):
            res = gate_checks.run_ratchet_check(
                str(self.repo),
                "baseline.json",
                cmd,
                check_name="lint",
                allow_exec=True,
                trust_store_path=self.trust_store,
            )

        self.assertTrue(res["passed"], msg=f"Unexpected failure: {res}")
        dumped = dump_file.read_text(encoding="utf-8")
        dumped_keys = {line.split("=", 1)[0] for line in dumped.splitlines() if "=" in line}
        for forbidden in injected:
            self.assertNotIn(forbidden, dumped_keys, msg=f"Sensitive env var leaked: {forbidden}")
        self.assertIn("GIT_TERMINAL_PROMPT=0", dumped.splitlines())

    def test_json_array_pass_prune_and_regression(self) -> None:
        (self.repo / "baseline.json").write_text('{"lint": 3}\n', encoding="utf-8")

        # Equal to baseline -> pass, no prune suggested
        res_eq = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            "echo '[1, 2, 3]'; exit 1",
            check_name="lint",
            allow_exec=True,
        )
        self.assertTrue(res_eq["passed"])
        self.assertEqual(res_eq["current"], 3)
        self.assertEqual(res_eq["baseline"], 3)
        self.assertEqual(res_eq["regression"], 0)
        self.assertFalse(res_eq["prune_suggested"])

        # Below baseline -> pass + prune_suggested
        res_lt = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            "echo '[1]'",
            check_name="lint",
            allow_exec=True,
        )
        self.assertTrue(res_lt["passed"])
        self.assertEqual(res_lt["current"], 1)
        self.assertTrue(res_lt["prune_suggested"])
        self.assertEqual(res_lt["suggested_baseline"], 1)

        # Above baseline -> fail + regression
        res_gt = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            "echo '[1, 2, 3, 4, 5]'; exit 1",
            check_name="lint",
            allow_exec=True,
        )
        self.assertFalse(res_gt["passed"])
        self.assertEqual(res_gt["status"], "failed")
        self.assertEqual(res_gt["current"], 5)
        self.assertEqual(res_gt["regression"], 2)
        self.assertFalse(res_gt["prune_suggested"])

    def test_text_output_summary_lines_and_empty_output_exit_codes(self) -> None:
        (self.repo / "baseline.json").write_text('{"lint": 2}\n', encoding="utf-8")

        # Ruff-like text output with summary footer lines -> only 2 violations counted
        cmd_ruff = (
            "printf 'a.py:1:1: F401 unused\\nb.py:2:1: E501 long\\n"
            "Found 2 errors.\\n[*] 1 fixable with the --fix option.\\n'; exit 1"
        )
        res_ruff = gate_checks.run_ratchet_check(
            str(self.repo), "baseline.json", cmd_ruff, check_name="lint", allow_exec=True
        )
        self.assertTrue(res_ruff["passed"])
        self.assertEqual(res_ruff["current"], 2)

        # Exit 0 + empty output -> 0
        res_empty_ok = gate_checks.run_ratchet_check(
            str(self.repo), "baseline.json", "true", check_name="lint", allow_exec=True
        )
        self.assertTrue(res_empty_ok["passed"])
        self.assertEqual(res_empty_ok["current"], 0)

        # Exit 0 + "All checks passed!" -> 0
        res_all_ok = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            "echo 'All checks passed!'",
            check_name="lint",
            allow_exec=True,
        )
        self.assertTrue(res_all_ok["passed"])
        self.assertEqual(res_all_ok["current"], 0)

        # Exit 1 + empty output -> 1
        (self.repo / "zero.json").write_text('{"lint": 0}\n', encoding="utf-8")
        res_empty_fail = gate_checks.run_ratchet_check(
            str(self.repo), "zero.json", "false", check_name="lint", allow_exec=True
        )
        self.assertFalse(res_empty_fail["passed"])
        self.assertEqual(res_empty_fail["current"], 1)
        self.assertEqual(res_empty_fail["regression"], 1)

    def test_supported_baseline_json_formats(self) -> None:
        # Format 1: {"checks": {"typecheck": 2}}
        (self.repo / "b1.json").write_text('{"checks": {"typecheck": 2}}\n', encoding="utf-8")
        r1 = gate_checks.run_ratchet_check(
            str(self.repo),
            "b1.json",
            "printf 'e1\\ne2\\n'; exit 1",
            check_name="typecheck",
            allow_exec=True,
        )
        self.assertTrue(r1["passed"])
        self.assertEqual(r1["baseline"], 2)

        # Format 2: {"max_violations": 1}
        (self.repo / "b2.json").write_text('{"max_violations": 1}\n', encoding="utf-8")
        r2 = gate_checks.run_ratchet_check(
            str(self.repo),
            "b2.json",
            "printf 'e1\\ne2\\n'; exit 1",
            check_name="typecheck",
            allow_exec=True,
        )
        self.assertFalse(r2["passed"])
        self.assertEqual(r2["baseline"], 1)
        self.assertEqual(r2["regression"], 1)

    def test_baseline_security_blocks_traversal_symlink_dup_keys_and_bool(self) -> None:
        outside = self.tmp / "outside_baseline.json"
        outside.write_text('{"lint": 999}\n', encoding="utf-8")
        marker = self.repo / "SHOULD_NOT_RUN"
        cmd = f"touch {marker}"

        # 1. Path traversal
        r_trav = gate_checks.run_ratchet_check(
            str(self.repo), "../outside_baseline.json", cmd, allow_exec=True
        )
        self.assertFalse(r_trav["passed"])
        self.assertEqual(r_trav["status"], "error")
        self.assertFalse(marker.exists())

        # 2. Absolute path
        r_abs = gate_checks.run_ratchet_check(
            str(self.repo), str(outside), cmd, allow_exec=True
        )
        self.assertFalse(r_abs["passed"])
        self.assertEqual(r_abs["status"], "error")

        # 3. .git path
        r_git = gate_checks.run_ratchet_check(
            str(self.repo), ".git/config", cmd, allow_exec=True
        )
        self.assertFalse(r_git["passed"])
        self.assertEqual(r_git["status"], "error")

        # 4. Symlink baseline file
        os.symlink(str(outside), str(self.repo / "sym_base.json"))
        r_sym = gate_checks.run_ratchet_check(
            str(self.repo), "sym_base.json", cmd, allow_exec=True
        )
        self.assertFalse(r_sym["passed"])
        self.assertEqual(r_sym["status"], "error")

        # 5. Symlink intermediate directory escaping worktree
        outside_dir = self.tmp / "ext_dir"
        outside_dir.mkdir()
        (outside_dir / "base.json").write_text('{"lint": 100}\n', encoding="utf-8")
        os.symlink(str(outside_dir), str(self.repo / "ext_link"))
        r_parent = gate_checks.run_ratchet_check(
            str(self.repo), "ext_link/base.json", cmd, allow_exec=True
        )
        self.assertFalse(r_parent["passed"])
        self.assertEqual(r_parent["status"], "error")

        # 6. Duplicate keys in JSON
        (self.repo / "dup.json").write_text('{"lint": 100, "lint": 1}\n', encoding="utf-8")
        r_dup = gate_checks.run_ratchet_check(
            str(self.repo), "dup.json", cmd, allow_exec=True
        )
        self.assertFalse(r_dup["passed"])
        self.assertIn("Duplicate", r_dup["error"])

        # 7. Boolean baseline value rejected
        (self.repo / "bool.json").write_text('{"lint": true}\n', encoding="utf-8")
        r_bool = gate_checks.run_ratchet_check(
            str(self.repo), "bool.json", cmd, allow_exec=True
        )
        self.assertFalse(r_bool["passed"])
        self.assertEqual(r_bool["status"], "error")
        self.assertFalse(marker.exists())

    def test_timeout_handling(self) -> None:
        (self.repo / "baseline.json").write_text('{"lint": 0}\n', encoding="utf-8")
        res = gate_checks.run_ratchet_check(
            str(self.repo),
            "baseline.json",
            "sleep 5",
            check_name="lint",
            allow_exec=True,
            timeout=0.2,  # type: ignore[arg-type]
        )
        self.assertFalse(res["passed"])
        self.assertEqual(res["status"], "timeout")


class TestRunStaticGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.repo = self.tmp / "repo"
        self.trust_store = self.tmp / "state" / "trusted_hooks.json"
        _init_git_repo(self.repo)

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_defaults_without_repo_config_run_only_secret_scan(self) -> None:
        res_clean = gate_checks.run_static_gates(str(self.repo), trust_store_path=self.trust_store)
        self.assertTrue(res_clean["passed"])
        self.assertTrue(res_clean["secret_scan"]["passed"])
        self.assertIsNone(res_clean["new_file_line_budget"])
        self.assertEqual(res_clean["ratchets"], [])

        # Adding a leaked secret fails default static gates
        (self.repo / "leak.py").write_text(
            'KEY = "sk-proj-StaticGateLeak12345678901"\n',
            encoding="utf-8",
        )
        res_bad = gate_checks.run_static_gates(str(self.repo), trust_store_path=self.trust_store)
        self.assertFalse(res_bad["passed"])
        self.assertFalse(res_bad["secret_scan"]["passed"])

    def test_configured_gates_respect_allow_repo_commands_and_enforce_all_checks(self) -> None:
        marker = self.repo / "UNTRUSTED_EXEC"
        (self.repo / ".ratchet.json").write_text(
            json.dumps({"lint": 2, "typecheck": 1}) + "\n",
            encoding="utf-8",
        )
        (self.repo / ".agent-company.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "gate": {
                        "secret_scan": True,
                        "max_new_file_lines": 5,
                        "ratchet_baseline_file": ".ratchet.json",
                        "lint_command": f"touch {marker} && echo '[1, 2, 3]'",
                        "typecheck_command": "echo '[]'",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", ".ratchet.json", ".agent-company.json")
        _git(self.repo, "commit", "-q", "-m", "add gate config")

        # 1. With allow_repo_commands=False -> commands MUST NOT execute
        res_untrusted = gate_checks.run_static_gates(
            str(self.repo),
            allow_repo_commands=False,
            trust_store_path=self.trust_store,
        )
        self.assertTrue(res_untrusted["passed"])
        self.assertFalse(marker.exists())
        self.assertEqual(len(res_untrusted["ratchets"]), 2)
        self.assertTrue(all(r["status"] == "skipped_untrusted" for r in res_untrusted["ratchets"]))

        # 2. With allow_repo_commands=True -> lint regresses (3 > 2), typecheck passes (0 <= 1)
        res_exec = gate_checks.run_static_gates(
            str(self.repo),
            allow_repo_commands=True,
            trust_store_path=self.trust_store,
        )
        self.assertFalse(res_exec["passed"])
        by_name = {r["check_name"]: r for r in res_exec["ratchets"]}
        self.assertFalse(by_name["lint"]["passed"])
        self.assertEqual(by_name["lint"]["regression"], 1)
        self.assertTrue(by_name["typecheck"]["passed"])
        self.assertTrue(by_name["typecheck"]["prune_suggested"])

        # 3. New file exceeding line budget triggers failure even if ratchets are skipped
        (self.repo / "too_long.py").write_text("x = 1\n" * 8, encoding="utf-8")
        res_lines = gate_checks.run_static_gates(
            str(self.repo),
            allow_repo_commands=False,
            trust_store_path=self.trust_store,
        )
        self.assertFalse(res_lines["passed"])
        self.assertIsNotNone(res_lines["new_file_line_budget"])
        self.assertFalse(res_lines["new_file_line_budget"]["passed"])
        self.assertEqual(res_lines["new_file_line_budget"]["violations"][0]["file"], "too_long.py")

    def test_secret_scan_disabled_and_invalid_repo_config_fails_closed(self) -> None:
        (self.repo / ".agent-company.json").write_text(
            json.dumps({"version": 1, "gate": {"secret_scan": False}}) + "\n",
            encoding="utf-8",
        )
        (self.repo / "secret.py").write_text('K = "sk-proj-DisabledScan12345678901"\n', encoding="utf-8")
        res_off = gate_checks.run_static_gates(str(self.repo))
        self.assertTrue(res_off["passed"])
        self.assertTrue(res_off["secret_scan"]["skipped"])

        # Malformed repo config (duplicate JSON keys) -> fail-closed
        (self.repo / ".agent-company.json").write_text(
            '{"version": 1, "version": 1}\n',
            encoding="utf-8",
        )
        res_err = gate_checks.run_static_gates(str(self.repo))
        self.assertFalse(res_err["passed"])
        self.assertIn("error", res_err)

    def test_long_secrets_over_256_chars_caught_without_tail_leak_and_linear_speed(self) -> None:
        tail_marker = "UNIQUE_TAIL_LEAK_MARKER_987654321"
        long_jwt = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9." + ("A" * 320) + "." + tail_marker
        long_bearer = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9." + ("B" * 320) + "." + tail_marker
        long_unquoted = ("C" * 320) + tail_marker

        (self.repo / "long_secrets.py").write_text(
            f'JWT_TOKEN = "{long_jwt}"\n'
            f'AUTH = "Bearer {long_bearer}"\n'
            f"POSTIZ_API_KEY={long_unquoted}\n",
            encoding="utf-8",
        )
        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res["passed"])
        self.assertGreaterEqual(len(res["findings"]), 3)
        for finding in res["findings"]:
            self.assertNotIn(tail_marker, finding["preview"])
            self.assertNotIn("A" * 50, finding["preview"])
            self.assertNotIn("B" * 50, finding["preview"])
            self.assertNotIn("C" * 50, finding["preview"])

        # Direct redaction also removes entire >256-char secrets without leaking tails
        redacted_bearer = gate_checks.redact_secrets_in_text(f"Authorization: Bearer {long_bearer}")
        self.assertNotIn(tail_marker, redacted_bearer)
        self.assertIn("[REDACTED]", redacted_bearer)
        redacted_quoted = gate_checks.redact_secrets_in_text(f'CLIENT_SECRET = "{long_jwt}"')
        self.assertNotIn(tail_marker, redacted_quoted)
        self.assertIn("[REDACTED]", redacted_quoted)

        # Linear O(N) performance on 50 KiB adversarial input
        payload_50k = ("-a" * 25_000) + '\nAPI_KEY="' + ("x" * 25_000)
        t0 = time.monotonic()
        gate_checks.redact_secrets_in_text(payload_50k)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.05, f"Potential ReDoS on 50KB input: {elapsed:.4f}s")

    def test_aws_basic_auth_private_key_id_and_git_add_intent_to_add(self) -> None:
        (self.repo / "cloud_creds.json").write_text(
            '{\n'
            '  "aws_key": "AKIAIOSFODNN7EXAMPLE",\n'
            '  "AWS_ACCESS_KEY_ID": "CustomAwsAccessKeyValue1234",\n'
            '  "private_key_id": "abcdef1234567890abcdef1234567890",\n'
            '  "header": "Authorization: Basic dXNlcjpwYXNzMTIzNDU2Nzg5"\n'
            '}\n',
            encoding="utf-8",
        )
        # Intent-to-add sensitive filename (`git add -N .env` -> porcelain ` A .env`)
        (self.repo / ".env").write_text("", encoding="utf-8")
        _git(self.repo, "add", "-N", ".env")

        res = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res["passed"])
        rules = {f["rule"] for f in res["findings"]}
        self.assertIn("aws_access_key", rules)
        self.assertIn("basic_auth", rules)
        self.assertIn("secret_assignment", rules)
        self.assertIn("sensitive_file_env", rules)

        # Ensure no raw secret value leaks into any finding preview
        for finding in res["findings"]:
            for raw in (
                "AKIAIOSFODNN7EXAMPLE",
                "CustomAwsAccessKeyValue1234",
                "abcdef1234567890abcdef1234567890",
                "dXNlcjpwYXNzMTIzNDU2Nzg5",
            ):
                self.assertNotIn(raw, finding["preview"])

    def test_unquoted_code_identifiers_ignored_while_real_secrets_still_caught(self) -> None:
        # Unquoted common variable references in code (e.g. `"x-api-key": api_key,`) must not false-positive
        (self.repo / "headers_code.py").write_text(
            'headers = {\n'
            '    "x-api-key": api_key,\n'
            '    "Authorization": bearer_token,\n'
            '    "client_secret": client_secret,\n'
            '    "password": password,\n'
            '}\n',
            encoding="utf-8",
        )
        res_clean = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertTrue(res_clean["passed"], f"Unexpected findings: {res_clean['findings']}")
        self.assertEqual(res_clean["findings"], [])

        # Quoted strings (even matching identifier names) and real unquoted secrets MUST still be caught
        (self.repo / "real_leaks.py").write_text(
            'a = {"x-api-key": "api_key_real_value"}\n'
            'b = {"x-api-key": "secret123456"}\n'
            'c = {"x-api-key": "api_key"}\n'
            'x-api-key: live_9a8b7c6d\n',
            encoding="utf-8",
        )
        res_dirty = gate_checks.scan_git_diff_secrets(str(self.repo))
        self.assertFalse(res_dirty["passed"])
        finding_lines = {f["line"] for f in res_dirty["findings"] if f["file"] == "real_leaks.py"}
        self.assertEqual(finding_lines, {1, 2, 3, 4})
        for finding in res_dirty["findings"]:
            for raw in ("api_key_real_value", "secret123456", "live_9a8b7c6d"):
                self.assertNotIn(raw, finding["preview"])


if __name__ == "__main__":
    unittest.main()
