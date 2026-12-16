"""Unit tests for company/lib/engine_health.py.

Run with either:
  python3 -B -m unittest company/test_engine_health.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_engine_health.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

from lib import engine_health, run_ledger  # noqa: E402


class EngineHealthTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.db_path = self.tmp / "runs" / "ledger.sqlite"
        self.enterContext(mock.patch.dict(os.environ, {
            "CREW_RUNS_DIR": str(self.db_path.parent),
            "CREW_LEDGER_DB": str(self.db_path),
            "CREW_TRUSTED_HOOKS_PATH": str(self.db_path.parent / "trusted_hooks.json"),
        }))
        self.cooldowns_path = self.tmp / "runs" / "cooldowns.json"
        self.chains_path = self.tmp / "company" / "chains.json"
        self.chains_local_path = self.tmp / "company" / "chains.local.json"
        self.chains_path.parent.mkdir(parents=True, exist_ok=True)
        self.cooldowns_path.parent.mkdir(parents=True, exist_ok=True)

        self.base_chains = {
            "code": [
                {"engine": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                {"engine": "agy", "model": "gemini-4-hydrogen-high"},
                {"engine": "codex", "model": "gpt-6.1-sol", "effort": "high"},
            ],
            "fast": [
                {"engine": "codex", "model": "gpt-6.1-sol", "effort": "medium"},
                {"engine": "agy", "model": "gemini-4-carbon-medium"},
            ],
        }
        self.chains_path.write_text(json.dumps(self.base_chains), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def _insert_attempt(
        self,
        ledger: run_ledger.RunLedger,
        *,
        run_id: str,
        task_id: str,
        engine: str,
        model: str,
        outcome: str,
        started_at: float,
        duration_ms: int | None = 1000,
    ) -> str:
        att_id = ledger.record_attempt_start(run_id, task_id, engine, model)
        if outcome != "running":
            ledger.record_attempt_finish(att_id, outcome, duration_ms=duration_ms)
        conn = ledger._open_connection()
        try:
            finished_at = None if outcome == "running" else started_at + ((duration_ms or 0) / 1000.0)
            conn.execute(
                "UPDATE attempts SET started_at = ?, finished_at = ? WHERE attempt_id = ?",
                (started_at, finished_at, att_id),
            )
        finally:
            conn.close()
        return att_id

    # --- 1. Failure classification & cooldown duration parsing ---

    def test_classify_failure_separates_blocked_quota_timeout_and_failed(self) -> None:
        self.assertEqual(engine_health.classify_failure("429 rate limit", timed_out=True), "timeout")
        self.assertEqual(engine_health.classify_failure("Violation of terms of service"), "account_blocked")
        self.assertEqual(engine_health.classify_failure("Model disabled in this account"), "account_blocked")
        self.assertEqual(engine_health.classify_failure("Your account has been suspended"), "account_blocked")
        # account_blocked takes precedence over quota keywords when both appear
        self.assertEqual(
            engine_health.classify_failure("429: account is suspended due to violation of terms of service"),
            "account_blocked",
        )

        for quota_msg in (
            "ERROR: You've hit your usage limit. Upgrade to Pro",
            "Individual quota reached. Resets in 1h2m3s.",
            "Quota exceeded for model",
            "HTTP 429 Too Many Requests",
            "Rate limit hit",
            "RESOURCE_EXHAUSTED: try again later",
        ):
            self.assertEqual(
                engine_health.classify_failure(quota_msg),
                "quota_exceeded",
                f"Expected quota_exceeded for {quota_msg!r}",
            )

        self.assertEqual(engine_health.classify_failure("SyntaxError: invalid syntax"), "failed")
        self.assertEqual(engine_health.classify_failure(""), "failed")
        self.assertEqual(engine_health.classify_failure(None), "failed")

    def test_parse_cooldown_policy_and_seconds(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"CREW_COOLDOWN": "15m", "CREW_BLOCKED_COOLDOWN": "4h"},
            clear=False,
        ):
            self.assertEqual(engine_health.parse_cooldown_policy("SyntaxError"), ("failed", 0))
            self.assertEqual(engine_health.parse_cooldown_policy("timeout", timed_out=True), ("timeout", 0))
            self.assertEqual(
                engine_health.parse_cooldown_policy("You've hit your usage limit"),
                ("quota_exceeded", 900),
            )
            self.assertEqual(
                engine_health.parse_cooldown_policy("Individual quota reached. Resets in 1h2m3s."),
                ("quota_exceeded", 3723),
            )
            # Capped at 4h (14400s)
            self.assertEqual(
                engine_health.parse_cooldown_policy("Quota reached. Resets in 9h0m0s."),
                ("quota_exceeded", 14400),
            )
            # Floored at 60s
            self.assertEqual(
                engine_health.parse_cooldown_policy("Quota reached. Resets in 15s."),
                ("quota_exceeded", 60),
            )
            # Account blocked defaults to 4h
            self.assertEqual(
                engine_health.parse_cooldown_policy("Violation of terms of service"),
                ("account_blocked", 14400),
            )
            self.assertEqual(
                engine_health.parse_cooldown_seconds("Individual quota reached. Resets in 2m."),
                120,
            )

        # Independent CREW_COOLDOWN=0 vs CREW_BLOCKED_COOLDOWN=2h
        with mock.patch.dict(
            os.environ,
            {"CREW_COOLDOWN": "0", "CREW_BLOCKED_COOLDOWN": "2h"},
            clear=False,
        ):
            self.assertEqual(engine_health.parse_cooldown_seconds("429 rate limit"), 0)
            self.assertEqual(engine_health.parse_cooldown_seconds("disabled in this account"), 7200)

        with self.assertRaises(ValueError):
            engine_health.parse_duration_seconds("not-a-duration")

    def test_cooldown_policy_limits_classification_to_the_error_tail(self) -> None:
        earlier_output = "command output: account suspended, 429\n" + "normal output\n" * 19
        parse_policy = engine_health.parse_cooldown_policy
        self.assertEqual(parse_policy(earlier_output + "SyntaxError\n"), ("failed", 0))
        self.assertEqual(parse_policy("HTTP 429 " + "x" * 2000 + " SyntaxError"), ("failed", 0))
        self.assertEqual(
            parse_policy(
                "Resets in 4h\n" + earlier_output + "HTTP 429\n" + " \n" * 30,
                default_cooldown="15m",
            ),
            ("quota_exceeded", 900),
        )

    # --- 2. Cold start without existing DB or cooldowns ---

    def test_cold_start_missing_db_and_cooldowns_does_not_create_db(self) -> None:
        self.assertFalse(self.db_path.exists())
        report = engine_health.get_engine_health(
            window_hours=24.0,
            db_path=self.db_path,
            cooldowns_path=self.cooldowns_path,
            chains_path=self.chains_path,
            chains_local_path=self.chains_local_path,
            now=1_800_000_000.0,
        )
        # Must NOT create an empty SQLite file on a read-only check
        self.assertFalse(self.db_path.exists())
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["summary"]["models_total"], 4)
        self.assertEqual(report["summary"]["healthy"], 4)
        self.assertEqual(report["summary"]["attempts_total"], 0)
        self.assertEqual(report["summary"]["chains_ready"], 2)

        for model_stats in report["models"]:
            self.assertIsNone(model_stats["success_rate"])
            self.assertIsNone(model_stats["avg_duration_sec"])
            self.assertIsNone(model_stats["p95_duration_sec"])
            self.assertEqual(model_stats["consecutive_failures"], 0)
            self.assertEqual(model_stats["status"], "healthy")

        self.assertEqual(report["chains"]["code"]["ready_entry"]["label"], "codex/gpt-6.2-sol")
        self.assertEqual(report["chains"]["code"]["chain_status"], "ready")

    # --- 3. Sliding-window metrics: success_rate, avg, p95, consecutive_failures ---

    def test_metrics_success_rate_p95_consecutive_failures_and_window(self) -> None:
        now = 1_800_000_000.0
        ledger = run_ledger.RunLedger(self.db_path)

        # 20 ok attempts with durations 1s..20s -> avg=10.5s, p95=19.0s, success_rate=1.0
        for i in range(1, 21):
            self._insert_attempt(
                ledger,
                run_id="r1",
                task_id=f"T{i}",
                engine="codex",
                model="gpt-6.2-sol",
                outcome="ok",
                started_at=now - (1000 - i * 10),
                duration_ms=i * 1000,
            )
        # Add a running attempt and a cooldown_skip (must not lower success_rate or increment consec fail)
        self._insert_attempt(
            ledger,
            run_id="r1",
            task_id="T-run",
            engine="codex",
            model="gpt-6.2-sol",
            outcome="running",
            started_at=now - 5,
            duration_ms=None,
        )
        self._insert_attempt(
            ledger,
            run_id="r1",
            task_id="T-skip",
            engine="codex",
            model="gpt-6.2-sol",
            outcome="cooldown_skip",
            started_at=now - 4,
            duration_ms=0,
        )
        # Add an old failed attempt outside the 24h window (must be excluded)
        self._insert_attempt(
            ledger,
            run_id="r-old",
            task_id="T-old",
            engine="codex",
            model="gpt-6.2-sol",
            outcome="failed",
            started_at=now - 48 * 3600,
            duration_ms=999_000,
        )

        # Degraded model A: [ok, failed, timeout, quota_exceeded] -> consec=3, sr=0.25 -> degraded
        seq_a = [
            ("ok", now - 400, 2000),
            ("failed", now - 300, 4000),
            ("timeout", now - 200, 6000),
            ("quota_exceeded", now - 100, 8000),
        ]
        for idx, (out, ts, dur) in enumerate(seq_a):
            self._insert_attempt(
                ledger,
                run_id="r2",
                task_id=f"A{idx}",
                engine="agy",
                model="gemini-4-hydrogen-high",
                outcome=out,
                started_at=ts,
                duration_ms=dur,
            )

        # Degraded model B: [failed, failed, ok] -> consec=0, sr=1/3 < 0.5 -> still degraded
        seq_b = [
            ("failed", now - 300, 1000),
            ("failed", now - 200, 1000),
            ("ok", now - 100, 1000),
        ]
        for idx, (out, ts, dur) in enumerate(seq_b):
            self._insert_attempt(
                ledger,
                run_id="r3",
                task_id=f"B{idx}",
                engine="codex",
                model="gpt-6.1-sol",
                outcome=out,
                started_at=ts,
                duration_ms=dur,
            )

        # Single transient failure on carbon -> finished=1, consec=1 -> remains healthy
        self._insert_attempt(
            ledger,
            run_id="r4",
            task_id="C0",
            engine="agy",
            model="gemini-4-carbon-medium",
            outcome="failed",
            started_at=now - 50,
            duration_ms=500,
        )

        report = engine_health.get_engine_health(
            window_hours=24.0,
            db_path=self.db_path,
            cooldowns_path=self.cooldowns_path,
            chains_path=self.chains_path,
            chains_local_path=self.chains_local_path,
            now=now,
        )

        m_sol = report["models_by_label"]["codex/gpt-6.2-sol"]
        self.assertEqual(m_sol["attempts_total"], 22)
        self.assertEqual(m_sol["ok_count"], 20)
        self.assertEqual(m_sol["other_count"], 2)
        self.assertEqual(m_sol["success_rate"], 1.0)
        self.assertEqual(m_sol["consecutive_failures"], 0)
        self.assertEqual(m_sol["status"], "healthy")
        # 20 durations (1..20s); cooldown_skip (0s) and running (None) are excluded from latency
        self.assertAlmostEqual(m_sol["avg_duration_sec"], 10.5, places=3)
        self.assertEqual(m_sol["p95_duration_sec"], 19.0)

        m_hyd = report["models_by_label"]["agy/gemini-4-hydrogen-high"]
        self.assertEqual(m_hyd["ok_count"], 1)
        self.assertEqual(m_hyd["failed_count"], 1)
        self.assertEqual(m_hyd["timeout_count"], 1)
        self.assertEqual(m_hyd["quota_count"], 1)
        self.assertEqual(m_hyd["success_rate"], 0.25)
        self.assertEqual(m_hyd["consecutive_failures"], 3)
        self.assertEqual(m_hyd["avg_duration_sec"], 5.0)
        self.assertEqual(m_hyd["p95_duration_sec"], 8.0)
        self.assertEqual(m_hyd["status"], "degraded")

        m_61 = report["models_by_label"]["codex/gpt-6.1-sol"]
        self.assertEqual(m_61["consecutive_failures"], 0)
        self.assertAlmostEqual(m_61["success_rate"], 0.3333, places=4)
        self.assertEqual(m_61["status"], "degraded")

        m_carb = report["models_by_label"]["agy/gemini-4-carbon-medium"]
        self.assertEqual(m_carb["consecutive_failures"], 1)
        self.assertEqual(m_carb["status"], "healthy")

        # `fast` chain has primary gpt-6.1-sol degraded -> chain_status is degraded with ready_entry=gpt-6.1-sol
        self.assertEqual(report["chains"]["fast"]["chain_status"], "degraded")
        self.assertEqual(report["chains"]["fast"]["ready_entry"]["label"], "codex/gpt-6.1-sol")
        self.assertEqual(report["chains"]["fast"]["degraded_count"], 1)
        self.assertEqual(report["chains"]["fast"]["healthy_count"], 1)

    # --- 4. Cooldowns, blocked status, and chains.local.json readiness ---

    def test_cooldowns_blocked_status_and_chain_readiness_with_local_overrides(self) -> None:
        now = 1_800_000_000.0
        ledger = run_ledger.RunLedger(self.db_path)

        # Latest attempt on gpt-6.1-sol is account_blocked (even without cooldown entry)
        self._insert_attempt(
            ledger,
            run_id="r-blk",
            task_id="T1",
            engine="codex",
            model="gpt-6.1-sol",
            outcome="account_blocked",
            started_at=now - 120,
            duration_ms=400,
        )

        # Cooldowns: gpt-6.2-sol cooled_down (quota), neon-high blocked via legacy TOS reason,
        # carbon-medium expired (must be ignored)
        cooldowns = {
            "codex/gpt-6.2-sol": {"until": now + 600, "reason": "429 usage limit"},
            "agy/gemini-4-neon-high": {
                "until": now + 7200,
                "reason": "Violation of terms of service",
            },
            "agy/gemini-4-carbon-medium": {"until": now - 10, "reason": "expired quota"},
        }
        self.cooldowns_path.write_text(json.dumps(cooldowns), encoding="utf-8")

        # chains.local.json overrides `fast` (all entries blocked/cooled -> exhausted)
        # and adds role override `roles.coder`
        local_chains = {
            "fast": [
                {"engine": "codex", "model": "gpt-6.2-sol"},
                {"engine": "agy", "model": "gemini-4-neon-high"},
            ],
            "roles": {
                "coder": [
                    {"engine": "codex", "model": "gpt-6.2-sol"},
                    {"engine": "agy", "model": "gemini-4-carbon-medium"},
                ]
            },
        }
        self.chains_local_path.write_text(json.dumps(local_chains), encoding="utf-8")

        report = engine_health.get_engine_health(
            window_hours=24.0,
            db_path=self.db_path,
            cooldowns_path=self.cooldowns_path,
            chains_path=self.chains_path,
            chains_local_path=self.chains_local_path,
            now=now,
        )

        # Verify model statuses
        self.assertEqual(report["models_by_label"]["codex/gpt-6.2-sol"]["status"], "cooled_down")
        self.assertEqual(report["models_by_label"]["codex/gpt-6.2-sol"]["cooldown_remaining_sec"], 600.0)
        self.assertEqual(report["models_by_label"]["codex/gpt-6.2-sol"]["cooldown_reason"], "429 usage limit")
        self.assertEqual(report["models_by_label"]["agy/gemini-4-neon-high"]["status"], "blocked")
        self.assertEqual(report["models_by_label"]["codex/gpt-6.1-sol"]["status"], "blocked")
        self.assertEqual(report["models_by_label"]["agy/gemini-4-carbon-medium"]["status"], "healthy")
        self.assertEqual(report["models_by_label"]["agy/gemini-4-carbon-medium"]["cooldown_remaining_sec"], 0.0)

        # `code` chain: entry 0 cooled_down, entry 1 healthy, entry 2 blocked -> ready_entry is entry 1
        code_chain = report["chains"]["code"]
        self.assertEqual(code_chain["chain_status"], "ready")
        self.assertEqual(code_chain["ready_entry"]["label"], "agy/gemini-4-hydrogen-high")
        self.assertEqual(code_chain["healthy_count"], 1)
        self.assertEqual(code_chain["cooled_count"], 1)
        self.assertEqual(code_chain["blocked_count"], 1)

        # `fast` chain (overridden by chains.local.json): all cooled/blocked -> exhausted
        fast_chain = report["chains"]["fast"]
        self.assertEqual(fast_chain["chain_status"], "exhausted")
        self.assertIsNone(fast_chain["ready_entry"])
        self.assertEqual(fast_chain["cooled_count"], 1)
        self.assertEqual(fast_chain["blocked_count"], 1)

        # `role:coder` chain from chains.local.json: entry 0 cooled_down, entry 1 healthy
        coder_chain = report["chains"]["role:coder"]
        self.assertEqual(coder_chain["chain_status"], "ready")
        self.assertEqual(coder_chain["ready_entry"]["label"], "agy/gemini-4-carbon-medium")

        # Verify CLI formatter output includes key telemetry and blocked guidance
        text = engine_health.format_engine_health_text(report)
        self.assertIn("Engine Health", text)
        self.assertIn("agy/gemini-4-hydrogen-high", text)
        self.assertIn("ready=NONE", text)
        self.assertIn("check chains.local.json", text)
        self.assertIn("10m", text)

        # Once a newer attempt on gpt-6.1-sol succeeds with 'ok', status recovers from blocked -> healthy
        self._insert_attempt(
            ledger,
            run_id="r-blk",
            task_id="T2",
            engine="codex",
            model="gpt-6.1-sol",
            outcome="ok",
            started_at=now - 10,
            duration_ms=800,
        )
        recovered = engine_health.get_engine_health(
            window_hours=24.0,
            db_path=self.db_path,
            cooldowns_path=self.cooldowns_path,
            chains_path=self.chains_path,
            chains_local_path=self.chains_local_path,
            now=now,
        )
        self.assertEqual(recovered["models_by_label"]["codex/gpt-6.1-sol"]["status"], "healthy")

    def test_corrupt_json_files_produce_warnings_without_crashing(self) -> None:
        self.cooldowns_path.write_text("{broken json", encoding="utf-8")
        self.chains_local_path.write_text("[not-a-dict]", encoding="utf-8")

        report = engine_health.get_engine_health(
            window_hours=24.0,
            db_path=self.db_path,
            cooldowns_path=self.cooldowns_path,
            chains_path=self.chains_path,
            chains_local_path=self.chains_local_path,
            now=1_800_000_000.0,
        )
        self.assertEqual(report["status"], "ok")
        self.assertGreaterEqual(len(report["warnings"]), 2)
        text = engine_health.format_engine_health_text(report)
        self.assertIn("Warnings:", text)


if __name__ == "__main__":
    unittest.main()
