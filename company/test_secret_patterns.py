"""Shared secret and PII regressions through each scanner's entry point."""

import sys
import time
import unittest
from pathlib import Path

COMPANY_DIR = Path(__file__).resolve().parent
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

from lib import gate_checks, memory_guard, run_ledger, secret_patterns  # noqa: E402


def _memory_rules(text: str) -> list[str]:
    return memory_guard.check_memory_hygiene(text)["violations"]


def _diff_rules(text: str) -> list[str]:
    return [rule for rule, _ in gate_checks._scan_line_for_secrets(text)]


SCANNERS = (
    ("ledger", run_ledger.find_pii_or_secret_violations),
    ("memory", _memory_rules),
    ("diff", _diff_rules),
)


class TestSharedSecretPatterns(unittest.TestCase):
    def test_task_d_cases_are_detected_by_each_scanner(self) -> None:
        cases = (
            ("AWS_SECRET_ACCESS_KEY=sample42/ForTest+N7x", "secret_assignment"),
            ("ZALOCRM_READ_KEY=zk_r_0123456789abcdefabcd", "secret_assignment"),
            ("STRIPE_KEY=rk_0123456789abcdefabcd", "secret_assignment"),
            ("service-key=mockA1B2C3D4", "secret_assignment"),
            ("SERVICEKEY=mockA1B2C3D4", "secret_assignment"),
            ("DATABASE_URL=postgres://admin:MockPass99@db.internal:5432/app", "url_credentials"),
            ("api_key: |\n  mockA1B2C3D4\n", "secret_assignment"),
            ("api_key: >\n  mockA1B2C3D4\n", "secret_assignment"),
            ('PASSWORD="$up3rS3cretP@ss"', "secret_assignment"),
            ("PASSWORD='$-synthetic123'", "secret_assignment"),
            ('PASSWORD="foo(synthetic)"', "secret_assignment"),
            ("PASSWORD=Abc(123)xyzQQ", "secret_assignment"),
            ("eyJhbGciOiJub25lIn0.eyJzdWIiOiJtb2NrIn0.MockSig", "jwt"),
            ("goi 0 9 1 2 3 4 5 6 7 8", "vn_phone"),
            ("０９１２３４５６７８", "vn_phone"),
        )
        for scanner, scan in SCANNERS:
            for text, rule in cases:
                with self.subTest(scanner=scanner, text=text):
                    found = scan(text)
                    self.assertIn(rule, found)
                    if rule == "url_credentials":
                        self.assertNotIn("personal_email", found)

    def test_placeholder_rules_distinguish_literal_data_and_code(self) -> None:
        for _, scan in SCANNERS:
            self.assertEqual(scan('PASSWORD="${PASSWORD}"\nTOKEN=$SERVICE_TOKEN'), [])
        code = 'PASSWORD=foo(bar(value))\nTOKEN=process.env.TOKEN\nheaders={"x-api-key": api_key,}'
        self.assertEqual(_diff_rules(code), [])
        self.assertIn("secret_assignment", run_ledger.find_pii_or_secret_violations(code))

    def test_data_mode_exempts_only_structured_placeholders(self) -> None:
        for value in ("[REDACTED:secret]", "$SERVICE_TOKEN", "${PASSWORD}",
                      "<insert password>", "{{ password }}"):
            for code_context in (True, False):
                with self.subTest(value=value, code_context=code_context):
                    self.assertEqual(secret_patterns.find_secret_violations(
                        f'PASSWORD="{value}"', code_context=code_context
                    ), [])

        for value in ("your_synthetic_value", "example_value", "fake_value", "changeme",
                      "masked", "%(password)s", "********", "prefix-placeholder-suffix"):
            with self.subTest(value=value):
                text = f'PASSWORD="{value}"'
                self.assertEqual(_diff_rules(text), [])
                self.assertEqual(secret_patterns.find_secret_violations(text, code_context=False),
                                 [("secret_assignment", value)])

    def test_canonical_finder_returns_original_value(self) -> None:
        phone = "０９１２３４５６７８"
        self.assertEqual(
            secret_patterns.find_secret_violations(f"ﬁ {phone}", code_context=False),
            [("vn_phone", phone)],
        )

    def test_version_suffix_in_executable_path_is_not_an_email(self) -> None:
        for _, scan in SCANNERS:
            self.assertEqual(scan("/opt/homebrew/opt/python@3.13/bin/python3.13"), [])

    def test_adversarial_input_scans_in_under_one_second(self) -> None:
        cases = (
            ("long assignment name", "A" * 1_000_000 + "="),
            ("long token", "sk-" + "a" * 1_000_000),
            ("repeated UID prefix", "uid " * 250_000),
            ("email with no domain", "a." * 500_000 + "@"),
        )
        for scanner, scan in SCANNERS:
            for case, text in cases:
                with self.subTest(scanner=scanner, case=case):
                    start = time.monotonic()
                    scan(text)
                    self.assertLess(time.monotonic() - start, 1.0)
