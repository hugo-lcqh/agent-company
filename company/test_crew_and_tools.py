"""Offline unit & integration tests for bin/crew, workers.json, chains.json, tools.py, and install.sh.

Run with either:
  python3 company/test_crew_and_tools.py
  ~/.claude/company/.venv/bin/python -m unittest discover -s company -p 'test_*.py'
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
COMPANY_DIR = REPO_DIR / "company"
sys.path.insert(0, str(COMPANY_DIR))

import tools  # noqa: E402
from test_codex_provider import ENDPOINT, worker_config, write_provider_config


def run_state_env(runs_dir: Path):
    return {
        "CREW_RUNS_DIR": str(runs_dir),
        "CREW_LEDGER_DB": str(runs_dir / "ledger.sqlite"),
        "CREW_TRUSTED_HOOKS_PATH": str(runs_dir / "trusted_hooks.json"),
        "CREW_QUOTA_LIMIT": "0",
    }


@contextmanager
def load_crew_module(company_dir: Path, runs_dir: Path):
    env_patch = {"CREW_COMPANY_DIR": str(company_dir), **run_state_env(runs_dir)}
    with mock.patch.dict(os.environ, env_patch):
        os.environ.pop("CREW_WORKER", None)
        loader = importlib.machinery.SourceFileLoader("crew_mod", str(REPO_DIR / "bin" / "crew"))
        spec = importlib.util.spec_from_loader("crew_mod", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        yield module


BUSINESS_ROLES = {"product_manager", "researcher", "sales_consultant", "customer_success", "data_analyst",
                  "finance_analyst", "operations", "legal_privacy", "ads_strategist", "ads_analyst"}


def native_workers(workers):
    """Roles installed as gem-* subagents; business roles need `crew --run` isolation instead."""
    return {role: spec for role, spec in workers.items() if role not in BUSINESS_ROLES}


class CrewAndCompanyTestSuite(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.runs = self.tmp / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.crew = self.enterContext(load_crew_module(COMPANY_DIR, self.runs))
        self.quota_start = datetime.fromtimestamp(time.time() - 60)

    def tearDown(self):
        self.tmp_obj.cleanup()

    def quota_log(self, primary=90, weekly=0, reset=None):
        now = time.time()
        start = self.quota_start  # repeated writes in one test must target the same session
        home = self.tmp / "codex"
        day = home / "sessions" / start.strftime("%Y/%m/%d")
        day.mkdir(parents=True, exist_ok=True)
        path = day / f"rollout-{start:%Y-%m-%dT%H-%M-%S}-12345678-1234-4321-8123-123456789abc.jsonl"
        limits = {"primary": {"used_percent": primary, "resets_at": reset if reset is not None else now + 3600},
                  "secondary": {"used_percent": weekly, "resets_at": now + 3600}}
        path.write_text(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(),
                                    "payload": {"type": "token_count", "rate_limits": limits}}) + "\n")
        return home, path

    def test_codex_quota_snapshots(self):
        home, path = self.quota_log()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            self.assertEqual(self.crew.codex_usage(), (90, 0))
            (home / "auth.json").touch()
            self.assertEqual(self.crew.codex_usage(), (0, 0))
            (home / "auth.json").unlink()
            self.quota_log(reset=time.time() - 1, weekly=97)
            self.assertEqual(self.crew.codex_usage(), (0, 97))
            with path.open("a") as log:
                log.write(json.dumps({"timestamp": datetime.fromtimestamp(time.time() + 1, timezone.utc).isoformat(),
                                      "payload": {"type": "token_count", "rate_limits": None}}) + "\n")
            self.assertEqual(self.crew.codex_usage(), (0, 97))  # dòng không có số quota thì giữ số trước đó
            path.write_text("{broken\n")
            self.assertEqual(self.crew.codex_usage(), (0, 0))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.tmp / "missing")}):
            self.assertEqual(self.crew.codex_usage(), (0, 0))

    def test_server_routing_excludes_account_limits_even_with_openai_default(self):
        home, _ = self.quota_log(primary=100, weekly=100)
        write_provider_config(home)
        with mock.patch.dict(os.environ, CODEX_HOME=str(home)):
            self.assertEqual(self.crew.codex_usage(), (100, 100))
            self.assertEqual(self.crew._quota_snapshot({"codex"}), {})

    def test_codex_quota_scan_bounds(self):
        home, path = self.quota_log()
        os.environ["CODEX_HOME"] = str(home)
        line = path.read_bytes()
        padding = b"x" * (256 * 1024) + b"\n"
        path.write_bytes(line + padding)
        self.assertEqual(self.crew.codex_usage(), (0, 0))
        path.write_bytes(padding + line + b'{"payload":"token_count"')
        self.assertEqual(self.crew.codex_usage(), (90, 0))
        os.utime(path, (1000, 1000))
        for i in range(20):
            peer = path.with_name(path.name.replace("9abc.", f"{i:04x}."))
            peer.touch()
            os.utime(peer, (2000 + i, 2000 + i))
        self.assertEqual(self.crew.codex_usage(), (0, 0))
        os.utime(path, (3000, 3000))
        self.assertEqual(self.crew.codex_usage(), (90, 0))
        for day in ("01", "02"):
            (home / "sessions" / "9999" / "01" / day).mkdir(parents=True)
        self.assertEqual(self.crew.codex_usage(), (0, 0))

    def test_running_quota_counts_live_workers_by_group(self):
        ledger = self.crew.run_ledger.RunLedger(self.runs / "ledger.sqlite")
        start = ledger.record_attempt_start
        pid = os.getpid()
        start("q", "gemini", "agy", "gemini-neon", pid=pid)
        start("q", "claude", "agy", "gpt-shared", pid=pid)
        start("q", "missing", "codex", "astra")
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            child.wait(timeout=10)
        start("q", "dead", "codex", "astra", pid=child.pid)
        ledger.record_attempt_finish(start("q", "done", "codex", "astra", pid=pid), "ok")
        old = start("q", "old", "codex", "gpt-6.2-sol", pid=pid)
        with closing(sqlite3.connect(ledger.db_path)) as conn, conn:
            conn.execute("UPDATE attempts SET started_at=started_at-21601 WHERE attempt_id=?", (old,))
        start("q", "live", "codex", "gpt-6.3-astra", pid=pid)
        self.assertEqual(self.crew._running_quota(), {"codex": [20], "gemini": [10], "claude": [30]})
        corrupt = self.tmp / "corrupt"
        corrupt.write_bytes(b"not sqlite")
        with mock.patch.dict(os.environ, CREW_LEDGER_DB=str(corrupt)):
            self.assertEqual(self.crew._running_quota()["codex"], [])

    @staticmethod
    def worker_manifest():
        return {"task_id": "T1", "status": "completed", "summary": "ok", "files_changed": [],
                "tests": [], "evidence": [], "risks": [], "requires_decision": False, "next_action": ""}

    def test_quota_reserve_and_provider_fallback(self):
        for primary, weekly, gemini, level, failure, expected in (
            (65, 0, 100, "light", "", ["gemini-4-hydrogen-medium"]),
            (65, 0, 0, "normal", "", ["gpt-6.1-terra"]),
            (92, 0, 100, "normal", "failed", ["gemini-4-hydrogen-high", "claude-sonnet-5-5-medium"]),
            (0, 99, 100, "normal", "", ["gemini-4-hydrogen-high"]),
            (0, 0, 100, "check", "quota exceeded", ["gpt-6.2-sol", "gemini-4-neon-high"]),
            (0, 0, 100, "check", "request declined for security content", ["gpt-6.2-sol", "gpt-6.3-astra"]),
        ):
            with self.subTest(primary=primary, weekly=weekly, gemini=gemini, level=level, failure=failure):
                home, _ = self.quota_log(primary, weekly)
                calls = []

                def engine(entry, *args, **kwargs):
                    calls.append(entry["model"])
                    if failure and len(calls) == 1:
                        return None, self.crew.dispatch_guard.NotStarted(failure)
                    return self.worker_manifest(), ""

                with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="95"), \
                     mock.patch.dict(self.crew.ENGINES, codex=engine, agy=engine), \
                     mock.patch.object(self.crew, "agy_usage", return_value={
                         "gemini": (gemini, None), "claude": (0 if gemini == 0 else 100, None),
                     }):
                    self.assertEqual(self.crew.run_task("coder", "quota test", self.crew.workers(),
                                                       self.crew.chains(), level=level, explicit_run=f"quota-{primary}-{weekly}-{level}-{len(failure)}")[0], 0)
                self.assertEqual(calls, expected)
                self.crew.clear_cooldown("codex/gpt-6.2-sol")
        with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM attempts WHERE outcome='cooldown_skip' "
                                          "AND error_excerpt LIKE 'quota % còn khoảng %'").fetchone()[0], 0)

    def test_agy_quota_failure_skips_its_group_and_account_block_skips_both(self):
        chain = [{"engine": "agy", "model": model} for model in ("gemini-neon", "gemini-hydrogen", "gpt-shared")]
        workers = {"coder": {"prompt": "test", "chain": "code"}}
        cache = self.runs / "agy-usage.json"
        for error, expected in (("quota exceeded", ["gemini-neon", "gpt-shared"]),
                                ("account suspended", ["gemini-neon"])):
            with self.subTest(error=error):
                cache.write_text("{}")
                engine = mock.Mock(side_effect=[(None, self.crew.dispatch_guard.NotStarted(error)), (self.worker_manifest(), "")])
                with mock.patch.dict(self.crew.ENGINES, agy=engine):
                    code, _ = self.crew.run_task("coder", "quota test " + error, workers, {"code": chain})
                self.assertEqual(code, int(len(expected) == 1))
                self.assertEqual([call.args[0]["model"] for call in engine.call_args_list], expected)
                self.assertFalse(cache.exists())
                self.crew.clear_cooldown("agy/gemini-neon")

    def test_quota_parallel_reservations(self):
        home, _ = self.quota_log(55)
        barrier = threading.Barrier(9, timeout=20)
        calls = []

        def engine(entry, *args, **kwargs):
            calls.append(entry["engine"])
            barrier.wait()
            return self.worker_manifest(), ""

        workers = {"coder": {"prompt": "test", "chain": "code", "readonly": True}}
        chains = self.crew.chains()
        with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="95", CREW_MAX_WORKERS="9"), \
             mock.patch.dict(self.crew.ENGINES, codex=engine, agy=engine), \
             mock.patch.object(self.crew, "agy_usage", return_value={}), \
             ThreadPoolExecutor(max_workers=9) as pool:
            results = list(pool.map(lambda slot: self.crew.run_task("coder", f"quota {slot}", workers, chains, 9, slot), range(9)))
        self.assertTrue(all(result[0] == 0 for result in results))
        self.assertEqual((calls.count("codex"), calls.count("agy")), (2, 7))
        with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as db:
            outcomes = db.execute("SELECT outcome, COUNT(*) FROM attempts GROUP BY outcome")
            self.assertEqual(dict(outcomes), {"ok": 9, "cooldown_skip": 7})
            self.assertEqual(db.execute("SELECT SUM(fail_count) FROM tasks").fetchone(), (0,))

    def test_quota_waits_without_lock_and_stops_when_capacity_cannot_be_reserved(self):
        reset = int(time.time()) + 3600
        home, _ = self.quota_log(62, reset=reset)
        ledger = self.crew.run_ledger.RunLedger(self.runs / "ledger.sqlite")
        live = ledger.record_attempt_start("q", "live", "codex", "astra", pid=os.getpid())

        def finish_worker(seconds):
            self.assertEqual(seconds, 15)
            self.assertTrue(self.crew.QUOTA_LOCK.acquire(blocking=False))
            self.crew.QUOTA_LOCK.release()
            ledger.record_attempt_finish(live, "ok")

        engine = mock.Mock(return_value=(self.worker_manifest() | {"task_id": "WAIT1"}, ""))
        workers, chains = self.crew.workers(), self.crew.chains()
        with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="95"), \
             mock.patch.dict(self.crew.ENGINES, codex=engine, agy=engine), \
             mock.patch.object(self.crew.time, "sleep", side_effect=finish_worker) as sleep, redirect_stderr(StringIO()) as stderr:
            self.assertEqual(self.crew.run_task("coder", "Task WAIT1", workers, chains,
                                               level="critical", engine_filter="codex")[0], 0)
            sleep.assert_called_once_with(15)
            self.assertEqual(stderr.getvalue().count("chờ quota"), 1)
            engine.assert_called_once()
            self.quota_log(100, reset=reset)
            engine.reset_mock()
            sleep.reset_mock(side_effect=True)
            code, result = self.crew.run_task("coder", "Task STOP1", workers, chains,
                                              level="critical", engine_filter="codex")
            self.assertEqual(code, 1)
            self.assertIn(f"codex còn 0%, có lại {self.crew._local_time(self.crew._reset_iso(reset))}", result)
            sleep.assert_not_called()
            live = ledger.record_attempt_start("q", "live", "codex", "astra", pid=os.getpid())
            self.assertEqual(self.crew.run_task("coder", "Task STOP2", workers, chains,
                                               level="critical", engine_filter="codex")[0], 1)
            self.assertEqual(sleep.call_count, 120)
            engine.assert_not_called()
        with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts WHERE task_id='STOP2' "
                                        "AND outcome='cooldown_skip'").fetchone(), (1,))

    def test_agy_usage_parses_caches_and_fails_open(self):
        reset = "2026-12-28T05:25:08Z"
        stdout = (f"Gemini Models\tWeekly Limit Remaining\t72%\t{reset}\n"
                  "Gemini Models\t5 Hour Limit Remaining\t90%\t2026-12-27T04:00:00Z\n"
                  f"Claude & GPT Models\tWeekly Limit Remaining\t13%\t{reset}\n"
                  "Gemini Models\t5 Hour Limit Remaining\tbogus%\t-\n")
        command = ["agy", "usage"]
        with mock.patch.object(self.crew.subprocess, "run", return_value=subprocess.CompletedProcess(command, 0, stdout)) as run:
            self.assertEqual(self.crew.agy_usage(), {"gemini": (72, reset), "claude": (13, reset)})
            self.assertEqual(self.crew.agy_usage()["gemini"][0], 72)
            run.assert_called_once_with(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                        timeout=10, env=self.crew.clean_env(), check=True)
        cache = self.runs / "agy-usage.json"
        os.utime(cache, (time.time() - 61, time.time() - 61))
        home, _ = self.quota_log(100)
        engine = mock.Mock(return_value=(self.worker_manifest(), ""))
        workers, chains = self.crew.workers(), self.crew.chains()
        with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="95"), \
             mock.patch.dict(self.crew.ENGINES, agy=engine), \
             mock.patch.object(self.crew, "git_state", return_value=None), \
             mock.patch.object(self.crew.subprocess, "run", side_effect=subprocess.TimeoutExpired(command, 10)) as run:
            self.assertEqual(self.crew.run_task("coder", "quota test", workers, chains, level="critical")[0], 0)
            run.assert_called_once()
            self.assertEqual(engine.call_args.args[0]["model"], "gemini-4-neon-xhigh")
        with mock.patch.object(self.crew, "agy_usage") as usage, mock.patch.dict(self.crew.ENGINES, codex=engine):
            self.assertEqual(self.crew.run_task("coder", "quota disabled", workers, chains, level="critical")[0], 0)
            usage.assert_not_called()

    def test_changed_codex_login_and_recovered_agy_ignore_cooldown(self):
        home, _ = self.quota_log()
        workers, chains = self.crew.workers(), self.crew.chains()
        engine = mock.Mock(return_value=(self.worker_manifest(), ""))
        with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="95"), \
             mock.patch.dict(self.crew.ENGINES, codex=engine, agy=engine), \
             mock.patch.object(self.crew, "agy_usage", return_value={"gemini": (90, None)}):
            self.crew.record_cooldown("codex/gpt-6.3-astra", 600, outcome="account_blocked", now=time.time() - 1)
            self.assertEqual(self.crew.run_task("coder", "before login", workers, chains, level="critical")[0], 0)
            self.assertEqual(engine.call_args.args[0]["model"], "gemini-4-neon-xhigh")
            (home / "auth.json").touch()
            self.assertEqual(self.crew.run_task("coder", "after login", workers, chains, level="critical")[0], 0)
            self.assertEqual(engine.call_args.args[0]["model"], "gpt-6.3-astra")
            self.crew.record_cooldown("agy/gemini-4-neon-xhigh", 600, outcome="quota_exceeded")
            self.crew.record_cooldown("codex/gpt-6.3-astra", 600, outcome="account_blocked")
            self.assertEqual(self.crew.run_task("coder", "agy recovered", workers, chains, level="critical")[0], 0)
            self.assertEqual(engine.call_args.args[0]["model"], "gemini-4-neon-xhigh")

    def test_cooldowns_are_rechecked_mid_chain_and_use_the_attempt_start(self):
        home, _ = self.quota_log(20, 10)
        workers, chains = self.crew.workers(), self.crew.chains()
        ok = mock.Mock(return_value=(self.worker_manifest(), ""))
        failed = mock.Mock(return_value=(None, self.crew.dispatch_guard.NotStarted("429 quota exceeded")))
        with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="95"), \
             mock.patch.dict(self.crew.ENGINES, codex=failed, agy=ok), \
             mock.patch.object(self.crew, "agy_usage", side_effect=[{"gemini": (0, None)}, {"gemini": (90, None)}]):
            self.crew.record_cooldown("agy/gemini-4-neon-xhigh", 600, outcome="quota_exceeded")
            self.assertEqual(self.crew.run_task("coder", "recovers", workers, chains, level="critical")[0], 0)
            self.assertEqual(ok.call_args.args[0]["model"], "gemini-4-neon-xhigh")
        self.crew.COOLDOWNS.unlink()

        def old_login_fails(*args, **kwargs):
            time.sleep(0.02)
            (home / "auth.json").touch()
            return None, self.crew.dispatch_guard.NotStarted("account suspended")

        codex = mock.Mock()
        codex.side_effect = lambda *a, **k: old_login_fails() if codex.call_count == 1 else (self.worker_manifest(), "")
        with mock.patch.dict(os.environ, CODEX_HOME=str(home), CREW_QUOTA_LIMIT="0"), \
             mock.patch.dict(self.crew.ENGINES, codex=codex, agy=ok):
            for job in range(2):
                self.assertEqual(self.crew.run_task("coder", f"login changes {job}", workers, chains, level="critical")[0], 0)
        self.assertEqual(codex.call_count, 2)

    def test_quota_wait_limit_adds_up_and_excludes_engine_time(self):
        full, free = {"codex": (0, None), "gemini": (0, None), "claude": (0, None)}, (100, None)
        for last, expected in (({**full, "gemini": free}, 0), (full, 1)):
            snapshots = [full] * 60 + [{**full, "codex": free}] + [full] * 60 + [last]
            with self.subTest(expected=expected), mock.patch.dict(os.environ, CREW_QUOTA_LIMIT="95"), \
                 mock.patch.dict(self.crew.ENGINES, codex=mock.Mock(return_value=(None, self.crew.dispatch_guard.NotStarted("ordinary error"))),
                                 agy=mock.Mock(return_value=(self.worker_manifest(), ""))), \
                 mock.patch.object(self.crew, "_quota_snapshot", side_effect=snapshots), \
                 mock.patch.object(self.crew, "_running_quota",
                                   return_value={"codex": [20], "gemini": [], "claude": []}), \
                 mock.patch.object(self.crew, "git_state", return_value=None), \
                 mock.patch.object(self.crew.time, "sleep") as sleep, redirect_stderr(StringIO()) as stderr:
                code, result = self.crew.run_task("coder", f"waits twice {expected}", self.crew.workers(), self.crew.chains(),
                                                  level="critical")
                self.assertEqual((code, sleep.call_count), (expected, 120), result)
                self.assertEqual(stderr.getvalue().count("chờ quota"), 1)

    def test_stalled_lock_owner_and_bad_reset_time_do_not_stop_crew(self):
        self.crew.RUNS.mkdir(parents=True, exist_ok=True)
        with open(self.crew.RUNS / ".quota.lock", "w") as held, mock.patch.object(self.crew.time, "sleep") as sleep:
            self.crew.fcntl.flock(held, self.crew.fcntl.LOCK_EX)
            with self.crew._quota_lock():
                pass
            self.assertEqual(sleep.call_count, 120)
        for bad in ("malformed", "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"):
            self.assertEqual(self.crew._local_time(bad), bad)

    def test_quota_report_reads_only_allowed_cockpit_columns(self):
        home = self.tmp / "home"
        cockpit = home / ".cockpit_tools"
        cockpit.mkdir(parents=True)
        now = int(time.time())
        with closing(sqlite3.connect(cockpit / "codex_accounts.sqlite")) as db, db:
            db.execute("CREATE TABLE summaries(account_id, email, plan_type, secret)")
            db.executemany("INSERT INTO summaries VALUES (?, ?, ?, 'private')",
                           [(1, "alice@example.test", "pro"), (2, "bob@example.test", "plus")])
        with closing(sqlite3.connect(cockpit / "codex-quota-history-v1.sqlite")) as db, db:
            db.execute("CREATE TABLE quota_samples(account_id, observed_at, short_remaining, weekly_remaining, secret)")
            db.executemany("INSERT INTO quota_samples VALUES (?, ?, ?, ?, 'private')",
                           [(1, (now - 100) * 1000, 80, 96), (1, now - 10, 42, 56), (2, now * 1000, None, 72)])
        codex_home, _ = self.quota_log(20, 10)
        connect = sqlite3.connect
        reads = []

        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ:
                reads.append((table, column))
                if column == "secret":
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def read_only(database, **kwargs):
            self.assertTrue(database.endswith("?mode=ro"))
            db = connect(database, **kwargs)
            db.set_authorizer(authorize)
            return db

        with mock.patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(codex_home)), \
             mock.patch.object(self.crew, "agy_usage", return_value={"gemini": (72, None), "claude": (13, None)}), \
             mock.patch.object(self.crew.sqlite3, "connect", side_effect=read_only), redirect_stdout(StringIO()) as output:
            self.assertEqual(self.crew.run_subcommand("quota", ["--json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["codex"]["5h"]["remaining"], 80)
        self.assertEqual(result["agy"]["claude"]["remaining"], 13)
        self.assertEqual([acc["email"] for acc in result["cockpit"]], ["bo***@example.test", "al***@example.test"])
        self.assertEqual([acc["short_remaining"] for acc in result["cockpit"]], [None, 42])
        self.assertGreaterEqual(result["cockpit"][1]["changed_seconds_ago"], 10)
        self.assertEqual(set(reads), {("summaries", col) for col in ("account_id", "email", "plan_type")} |
                         {("quota_samples", col) for col in ("account_id", "observed_at", "short_remaining", "weekly_remaining")})
        with mock.patch.dict(os.environ, HOME=str(self.tmp), CODEX_HOME=str(codex_home)), \
             mock.patch.object(self.crew, "agy_usage", return_value={}), redirect_stdout(StringIO()) as output:
            self.assertEqual(self.crew.run_subcommand("quota", []), 0)
            self.assertIn("Cockpit Tools — không có dữ liệu quota", output.getvalue())

    def test_agy_empty_response_reports_transcript_error(self):
        logs = self.tmp / "brain" / "conv1" / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript.jsonl").write_text(
            json.dumps({"status": "DONE", "content": "read file"}) + "\n"
            + json.dumps({"status": "ERROR", "content": "Encountered error:\npermission check failed for write_file: user denied"}) + "\n"
            + json.dumps({"status": "CANCELED", "content": "Step was canceled"}) + "\n", encoding="utf-8")
        out = json.dumps({"status": "SUCCESS", "response": "", "conversation_id": "conv1"})
        done = subprocess.CompletedProcess([], 0, out, "")
        with mock.patch.object(self.crew, "AGY_BRAIN", self.tmp / "brain"), \
             mock.patch.object(self.crew.subprocess, "run", return_value=done):
            manifest, error = self.crew.run_agy({"model": "m"}, "p", "s.json", str(self.tmp), [], 5)
            self.assertIsNone(manifest)
            self.assertIn("permission check failed for write_file: user denied", error)
            self.assertEqual(self.crew.engine_health.parse_cooldown_policy(error)[1], 0)
            # Unknown or unsafe conversation ids never touch the filesystem outside the brain dir.
            self.assertEqual(self.crew._agy_last_error("../x"), "")
            done.stdout = json.dumps({"status": "SUCCESS", "response": "not json"})
            manifest, error = self.crew.run_agy({"model": "m"}, "p", "s.json", str(self.tmp), [], 5)
            self.assertIsNone(manifest)
            self.assertIn("none recorded", error)

    def test_agy_last_error_hardening_and_non_object_manifest(self):
        brain = self.tmp / "brain"
        brain.mkdir()

        def write_transcript(conv_id: str, text: str) -> Path:
            logs = brain / conv_id / ".system_generated" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            path = logs / "transcript.jsonl"
            path.write_text(text, encoding="utf-8")
            return path

        long_secret = "sk-proj-" + ("FakeTokenSegment" * 30)
        write_transcript("conv-long-secret", json.dumps({"status": "ERROR", "content": f"failed: {long_secret}"}) + "\n")
        boundary_secret = "sk-proj-BoundarySecret1234567890abcdef"
        write_transcript(
            "conv-boundary-secret",
            json.dumps({"status": "ERROR", "content": f"err {boundary_secret} " + ("z" * 385)}) + "\n",
        )
        write_transcript(
            "conv-trailing-corrupt",
            json.dumps({"status": "ERROR", "content": "kept previous error"}) + "\n"
            + json.dumps(["not", "an", "object"]) + "\n"
            + "123\n"
            + "{broken json\n",
        )

        huge = write_transcript("conv-huge", "")
        with huge.open("wb") as handle:
            handle.seek(5 * 1024 * 1024)
            handle.write(b"\n")

        outside_file = self.tmp / "outside.jsonl"
        outside_file.write_text(json.dumps({"status": "ERROR", "content": "outside secret"}) + "\n", encoding="utf-8")
        link_logs = brain / "conv-file-symlink" / ".system_generated" / "logs"
        link_logs.mkdir(parents=True)
        (link_logs / "transcript.jsonl").symlink_to(outside_file)

        outside_dir = self.tmp / "outside-conv"
        outside_logs = outside_dir / ".system_generated" / "logs"
        outside_logs.mkdir(parents=True)
        (outside_logs / "transcript.jsonl").write_text(
            json.dumps({"status": "ERROR", "content": "outside dir error"}) + "\n", encoding="utf-8"
        )
        (brain / "conv-dir-symlink").symlink_to(outside_dir, target_is_directory=True)

        fifo_logs = brain / "conv-fifo" / ".system_generated" / "logs"
        fifo_logs.mkdir(parents=True)
        os.mkfifo(fifo_logs / "transcript.jsonl")

        with mock.patch.object(self.crew, "AGY_BRAIN", brain):
            long_err = self.crew._agy_last_error("conv-long-secret")
            self.assertLessEqual(len(long_err), 400)
            self.assertNotIn("FakeTokenSegment", long_err)
            self.assertIn("[REDACTED", long_err)

            boundary_err = self.crew._agy_last_error("conv-boundary-secret")
            self.assertLessEqual(len(boundary_err), 400)
            self.assertNotIn("BoundarySecret", boundary_err)
            self.assertNotIn("1234567890abcdef", boundary_err)

            self.assertEqual(self.crew._agy_last_error("conv-trailing-corrupt"), "kept previous error")
            self.assertEqual(self.crew._agy_last_error("conv-huge"), "")
            self.assertEqual(self.crew._agy_last_error("conv-file-symlink"), "")
            self.assertEqual(self.crew._agy_last_error("conv-dir-symlink"), "")
            self.assertEqual(self.crew._agy_last_error("conv-fifo"), "")

            for bad_id in ("../x", "a/b", "..", ".", "conv.1", "", None, 123, ["conv-trailing-corrupt"], "-bad", "a" * 129):
                with self.subTest(bad_id=bad_id):
                    self.assertEqual(self.crew._agy_last_error(bad_id), "")

        workers = self.crew.workers()
        chain = {"fallback": [{"engine": "agy", "model": "first"}, {"engine": "codex", "model": "second"}]}
        expected_manifest = {
            "task_id": "T1", "status": "completed", "summary": "ok", "files_changed": [],
            "tests": [], "evidence": [], "risks": [], "requires_decision": False, "next_action": "",
        }
        for case, payload in enumerate((
            {"status": "SUCCESS", "response": "[1, 2, 3]"},
            {"status": "SUCCESS", "structured_output": ["not-a-dict"]},
            {"status": "SUCCESS", "response": "true"},
        )):
            with self.subTest(payload=payload):
                def fake_subproc(cmd, **kwargs):
                    if cmd[0] == "agy":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
                    Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(expected_manifest), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with mock.patch.object(self.crew.subprocess, "run", side_effect=fake_subproc), \
                     mock.patch.object(self.crew, "git_state", return_value=None):
                    manifest, err = self.crew.run_agy({"model": "m"}, "p", "s.json", str(self.tmp), [], 5)
                    self.assertIsNone(manifest)
                    self.assertIn("ended without a manifest", err)
                    code, result = self.crew.run_task(
                        "coder", "Task T1", {"coder": {**workers["coder"], "chain": "fallback"}},
                        chain, explicit_run=f"non-obj-{case}",
                    )
                    # SUCCESS without a handoff cannot establish that no write occurred.
                    self.assertEqual(code, 1, result)
                    self.assertIn("outcome_unknown", result)
                    self.assertNotIn("codex/second", result)
                    with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as conn:
                        self.assertEqual(conn.execute("SELECT engine, outcome FROM attempts WHERE run_id=?",
                                                      (f"non-obj-{case}",)).fetchall(), [("agy", "failed")])

    def test_run_agy_denies_global_mcp_for_all_roles(self):
        for readonly in (False, True):
            with self.subTest(readonly=readonly):
                captured = {}

                def fake_run(cmd, **kwargs):
                    captured["cmd"] = cmd
                    captured["env"] = kwargs.get("env", {})
                    out = json.dumps({"status": "SUCCESS", "structured_output": {"task_id": "T1"}})
                    return subprocess.CompletedProcess(cmd, 0, out, "")

                with mock.patch.object(self.crew.subprocess, "run", side_effect=fake_run):
                    manifest, error = self.crew.run_agy(
                        {"engine": "agy", "model": "gemini-4-neon-high"},
                        "prompt",
                        str(COMPANY_DIR / "schemas/manifest.json"),
                        str(self.tmp),
                        [str(self.runs)],
                        60,
                        readonly=readonly,
                    )
                self.assertEqual(manifest, {"task_id": "T1"})
                self.assertEqual(error, "")
                self.assertIn("--settings", captured["cmd"])
                settings_raw = captured["cmd"][captured["cmd"].index("--settings") + 1]
                settings = json.loads(settings_raw)
                self.assertEqual(settings.get("permissions", {}).get("deny"), ["mcp(*)"])
                self.assertEqual(captured["env"].get("CREW_WORKER"), "1")
                if readonly:
                    self.assertNotIn("--add-dir", captured["cmd"])
                else:
                    self.assertIn("--add-dir", captured["cmd"])

    def test_workers_and_chains_configuration(self):
        workers = json.loads((COMPANY_DIR / "workers.json").read_text(encoding="utf-8"))
        chains = json.loads((COMPANY_DIR / "chains.json").read_text(encoding="utf-8"))
        self.assertEqual(len(workers), 25)
        expected_chains = {"strategist": "think", "qc": "review", "frontend": "code", "social_growth": "fast"}
        for role, chain in expected_chains.items():
            with self.subTest(role=role):
                self.assertEqual(workers[role]["chain"], chain)

        for role, spec in workers.items():
            self.assertIn(spec["chain"], chains, f"{role} has unknown chain")
            self.assertTrue(spec["description"].strip(), f"{role} empty description")
            self.assertTrue(spec["prompt"].strip(), f"{role} empty prompt")
            self.assertNotIn("plan.json", spec["description"], "Outdated plan.json reference found")

        groups = {name: [self.crew._quota_group(e["engine"], e["model"]) for e in entries]
                  for name, entries in chains.items()}
        self.assertEqual(groups["check"], ["codex", "codex", "gemini", "claude"])
        self.assertEqual(groups["fast"], ["codex", "gemini"])
        for name in ("think", "review", "ui", "code", "hard"):
            self.assertEqual(groups[name], ["codex", "gemini", "claude"])

        # Read-only roles must carry readonly=True; SEO & QC must reference tools.py run_marketing_gate.
        self.assertTrue(workers["security_reviewer"].get("readonly"))
        self.assertTrue(workers["qc"].get("readonly"))
        self.assertIn("run_marketing_gate", workers["seo_writer"]["prompt"])
        self.assertIn("tools.py", workers["seo_writer"]["prompt"])
        self.assertIn("run_marketing_gate", workers["qc"]["prompt"])

        # Per-role chain and prompt overrides via chains.local.json & workers.local.json
        fake_co = self.tmp / "co"
        fake_co.mkdir()
        for name in ("workers.json", "chains.json", "contract.md", "tools.py", "schemas"):
            src = COMPANY_DIR / name
            (fake_co / name).symlink_to(src, target_is_directory=src.is_dir())
        (fake_co / "chains.local.json").write_text(
            json.dumps({"roles": {"coder": [{"engine": "agy", "model": "gemini-4-neon-xhigh"}]}}),
            encoding="utf-8",
        )
        (fake_co / "workers.local.json").write_text(
            json.dumps({"coder": {"prompt": "Custom coder prompt"}}),
            encoding="utf-8",
        )
        with load_crew_module(fake_co, self.runs) as local_crew:
            w_eff = local_crew.workers()
            c_eff = local_crew.chains()
            self.assertEqual(w_eff["coder"]["prompt"], "Custom coder prompt")
            entries, label = local_crew.chain_for_role("coder", w_eff["coder"], c_eff)
        self.assertEqual(label, "*coder")
        self.assertEqual(entries, [{"engine": "agy", "model": "gemini-4-neon-xhigh"}])

    def test_legal_privacy_role_configuration(self):
        workers = self.crew.workers()
        spec = workers["legal_privacy"]
        self.assertEqual(spec["chain"], "think")
        self.assertEqual(spec["dept"], "operations")
        self.assertEqual(spec["output"], "runs")
        self.assertNotIn("web_search", spec)
        self.assertFalse(spec.get("readonly", False))

    def test_departments_and_role_permissions(self):
        workers = self.crew.workers()
        self.assertEqual({s["dept"] for s in workers.values()},
                         {"engineering", "marketing", "product", "sales", "operations", "ads"})
        agency = (REPO_DIR / "skills/agency/SKILL.md").read_text()
        for role, spec in workers.items():
            if spec["dept"] not in ("engineering", "marketing"):
                self.assertIn(f"`{role}`", agency)
        self.assertEqual([r for r, s in workers.items() if "web_search" in s], ["researcher"])
        model = {"engine": "codex", "model": "test"}
        chain = {"code": [model], "review": [model]}
        expected_kinds = dict.fromkeys(("architect", "coder", "frontend", "qa", "security_reviewer",
                                       "devops", "debugger", "docs_writer"), "engineering")
        expected_kinds.update(dict.fromkeys(("strategist", "content", "seo_writer", "social_growth", "design", "qc"), "marketing"))
        expected_kinds.update(dict.fromkeys(("product_manager", "researcher", "sales_consultant", "customer_success",
                                            "data_analyst", "finance_analyst", "operations", "legal_privacy",
                                            "ads_strategist", "ads_analyst", "business_reviewer"), "moretech_ops"))
        self.assertEqual(set(expected_kinds), set(workers))
        for role, spec in workers.items():
            manifest = self.worker_manifest() | {"evidence": ["sample | local:demo | 2026-01-01 | line 1 | supported"]}
            if role == "architect":
                manifest["tasks"] = []
            with self.subTest(role=role), mock.patch.object(self.crew, "_planner_write_dir", return_value=self.runs) as write, \
                 mock.patch.dict(self.crew.ENGINES, {"codex": mock.Mock(return_value=(manifest, ""))}), \
                 mock.patch.object(self.crew, "git_state", return_value=None):
                single = {role: {**spec, "chain": "code"}}
                code, result = self.crew.run_task(role, "Task T1", single, chain, explicit_run=f"test-{role}")
                self.assertEqual(code, 0, result)
                self.assertEqual(write.called, role in ("architect", "strategist"))
                with closing(sqlite3.connect(self.runs / "ledger.sqlite")) as db:
                    kind, state = db.execute(
                        "SELECT kind,state FROM runs JOIN dispatch_receipts ON run_id=run WHERE run=?",
                        (f"test-{role}",)
                    ).fetchone()
                self.assertEqual((kind, state), (expected_kinds[role], "confirmed"))

    def test_isolated_workspaces_and_preflight(self):
        roles = ("product_manager", "researcher", "sales_consultant", "customer_success", "data_analyst",
                 "finance_analyst", "operations", "legal_privacy", "ads_strategist", "ads_analyst")
        workers = self.crew.workers()
        commands = []
        def invoke(cmd, **kwargs):
            commands.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"task_id": "T1", "status": "completed",
                "summary": "ok", "files_changed": [], "tests": [], "evidence": ["sample | local:demo | 2026-01-01 | line 1 | supported"], "risks": [],
                "requires_decision": False, "next_action": ""}))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        chain = {"code": [{"engine": "codex", "model": "test"}]}
        with mock.patch.object(self.crew.subprocess, "run", side_effect=invoke), \
             mock.patch.object(self.crew, "git_state", return_value=None):
            for role in roles:
                code, result = self.crew.run_task(role, "Task T1 company-runs/other/", {role: {**workers[role], "chain": "code"}},
                                                  chain, explicit_run="chosen")
                self.assertEqual(code, 0, result)
                cmd = commands[-1]
                self.assertEqual(cmd[cmd.index("-C") + 1], str(self.runs.resolve() / "chosen" / role))
                self.assertNotIn("--add-dir", cmd)
                self.assertNotIn(os.getcwd(), cmd)
                self.assertEqual(cmd[cmd.index("--web-search"):cmd.index("--web-search") + 2],
                                 ["--web-search", "cached"] if role == "researcher" else ["--web-search", "disabled"])
        for args in (["coder", "x", "researcher", "x"], ["--run", "../bad", "coder", "x"],
                     ["--run", "ledger.sqlite", "coder", "x"], ["--run", "report-", "architect", "x"],
                     ["--run", "report.", "researcher", "x"]):
            with self.subTest(args=args), mock.patch.object(sys, "argv", ["crew", *args]), \
                 mock.patch.dict(os.environ, {"CREW_RUN_ID": ""}), mock.patch.object(self.crew, "run_task") as run, \
                 redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                self.crew.main()
            self.assertEqual(error.exception.code, 2)
            run.assert_not_called()
        (self.runs / "linked").symlink_to(self.tmp, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.crew._isolated_write_dir("linked", "researcher")
        (self.runs / "chosen" / "linked").symlink_to(self.tmp, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.crew._isolated_write_dir("chosen", "linked")

    def test_fallback_search_and_explicit_planner_run(self):
        workers = self.crew.workers()
        chain = {"fallback": [{"engine": "agy", "model": "first"}, {"engine": "codex", "model": "second"}]}
        chain["review"] = chain["fallback"]
        commands = []
        def invoke(cmd, **kwargs):
            commands.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"task_id": "T1", "status": "completed",
                "summary": "ok", "files_changed": [], "tests": [], "evidence": ["sample | local:demo | 2026-01-01 | line 1 | supported"], "risks": [],
                "requires_decision": False, "next_action": "", **({"tasks": []} if role == "architect" else {})}))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(self.crew.subprocess, "run", side_effect=invoke), \
             mock.patch.dict(self.crew.ENGINES, {"agy": lambda *a, **k: (None, self.crew.dispatch_guard.NotStarted("failed"))}), \
             mock.patch.object(self.crew, "git_state", return_value=None):
            for role, spec in workers.items():
                code, result = self.crew.run_task(role, "Task T1", {role: {**spec, "chain": "fallback"}},
                                                  chain, explicit_run="chosen")
                self.assertEqual(code, 0, result)
                flags = commands[-1]
                self.assertEqual(flags[flags.index("--web-search"):flags.index("--web-search") + 2],
                                 ["--web-search", "cached"] if role == "researcher" else ["--web-search", "disabled"])
        with mock.patch.object(self.crew, "_planner_write_dir", return_value=self.runs) as planner, \
             mock.patch.dict(self.crew.ENGINES, {"codex": lambda *a, **k: (None, "failed")}), \
             mock.patch.object(self.crew, "git_state", return_value=None):
            self.crew.run_task("architect", "company-runs/other/", {"architect": {**workers["architect"], "chain": "code"}},
                               {"code": [{"engine": "codex", "model": "test"}]}, explicit_run="chosen", force_run=True)
            planner.assert_called_once_with("", "chosen")

    def test_usage_with_invalid_department(self):
        workers, chains = self.crew.workers(), self.crew.chains()
        workers["coder"]["dept"] = None
        workers["qa"]["dept"] = []
        with redirect_stderr(StringIO()) as output, self.assertRaises(SystemExit) as error:
            self.crew.usage(workers, chains)
        self.assertEqual(error.exception.code, 2)
        self.assertIn("[--run <slug>]", output.getvalue())
        self.assertIn("[--engine codex|agy]", output.getvalue())

    def test_engine_flag_filtering_ordering_and_validation(self):
        from lib import run_ledger

        fake_co = self.tmp / "engine_co"
        fake_co.mkdir()
        for name in ("workers.json", "contract.md", "tools.py", "schemas"):
            src = COMPANY_DIR / name
            (fake_co / name).symlink_to(src, target_is_directory=src.is_dir())
        (fake_co / "chains.json").write_text(json.dumps({
            "code": [
                {"engine": "codex", "model": "c1"},
                {"engine": "agy", "model": "a1"},
                {"engine": "codex", "model": "c2"},
                {"engine": "agy", "model": "a2"},
            ],
            "think": [
                {"engine": "codex", "model": "t-codex"},
                {"engine": "agy", "model": "t-agy"},
            ],
            "review": [
                {"engine": "codex", "model": "only-codex"},
            ],
            "ui": [{"engine": "agy", "model": "u1"}],
            "fast": [{"engine": "codex", "model": "f1"}],
        }), encoding="utf-8")

        manifest_ok = {
            "task_id": "T1",
            "status": "completed",
            "summary": "ok",
            "files_changed": [],
            "tests": [],
            "evidence": [],
            "risks": [],
            "requires_decision": False,
            "next_action": "",
        }

        with load_crew_module(fake_co, self.runs) as mod:
            # 1. --engine agy tries only agy entries in chain order, never codex
            codex_calls, agy_calls = [], []

            def fake_codex(entry, *args, **kwargs):
                codex_calls.append(entry["model"])
                return manifest_ok, ""

            def fake_agy_second_wins(entry, *args, **kwargs):
                agy_calls.append(entry["model"])
                if entry["model"] == "a1":
                    return None, mod.dispatch_guard.NotStarted("a1 failed")
                return manifest_ok, ""

            stdout = StringIO()
            with mock.patch.dict(mod.ENGINES, {"codex": fake_codex, "agy": fake_agy_second_wins}), \
                 mock.patch.object(mod, "git_state", return_value=None), \
                 mock.patch.object(sys, "argv", ["crew", "--engine", "agy", "coder", "Task T1"]), \
                 mock.patch("sys.stdout", stdout), \
                 self.assertRaises(SystemExit) as exit_ok:
                mod.main()
            self.assertEqual(exit_ok.exception.code, 0)
            self.assertEqual(codex_calls, [])
            self.assertEqual(agy_calls, ["a1", "a2"])
            self.assertIn("agy/a2", stdout.getvalue())
            self.assertIn("manifest=ok", stdout.getvalue())

            ledger = run_ledger.RunLedger(self.runs / "ledger.sqlite")
            attempts_1 = ledger.list_attempts(window_hours=24.0)
            self.assertEqual([(a["engine"], a["model"]) for a in reversed(attempts_1)],
                             [("agy", "a1"), ("agy", "a2")])

            # 2. Even when all agy entries fail, no codex attempt is tried or recorded
            agy_fail_calls = []

            def fake_agy_all_fail(entry, *args, **kwargs):
                agy_fail_calls.append(entry["model"])
                return None, mod.dispatch_guard.NotStarted(f"{entry['model']} failed")

            with mock.patch.dict(mod.ENGINES, {"codex": fake_codex, "agy": fake_agy_all_fail}), \
                 mock.patch.object(mod, "git_state", return_value=None), \
                 mock.patch.object(sys, "argv", ["crew", "--engine", "agy", "coder", "Task T2"]), \
                 mock.patch("sys.stdout", StringIO()), redirect_stderr(StringIO()), \
                 self.assertRaises(SystemExit) as exit_fail:
                mod.main()
            self.assertEqual(exit_fail.exception.code, 1)
            self.assertEqual(codex_calls, [])
            self.assertEqual(agy_fail_calls, ["a1", "a2"])
            attempts_2 = ledger.list_attempts(window_hours=24.0)
            self.assertTrue(all(a["engine"] == "agy" for a in attempts_2))
            self.assertEqual(len(attempts_2), 4)

            # 3. Both flag orders (--engine agy --run s and --run s --engine agy) work for isolated roles
            for order_slug, cli_flags in (
                ("eng-first", ["--engine", "agy", "--run", "eng-first"]),
                ("run-first", ["--run", "run-first", "--engine", "agy"]),
            ):
                seen_cwds = []

                def fake_agy_isolated(entry, prompt, schema, worker_cwd, dirs, timeout, readonly=False):
                    seen_cwds.append((entry["model"], worker_cwd))
                    return manifest_ok | {"task_id": "R1", "evidence": ["sample | local:demo | 2026-01-01 | line 1 | supported"]}, ""

                with self.subTest(order=order_slug), \
                     mock.patch.dict(mod.ENGINES, {"codex": fake_codex, "agy": fake_agy_isolated}), \
                     mock.patch.object(mod, "git_state", return_value=None), \
                     mock.patch.object(sys, "argv", ["crew", *cli_flags, "researcher", "Task R1"]), \
                     mock.patch("sys.stdout", StringIO()), \
                     self.assertRaises(SystemExit) as iso_exit:
                    mod.main()
                self.assertEqual(iso_exit.exception.code, 0)
                self.assertEqual(codex_calls, [])
                self.assertEqual(seen_cwds, [("t-agy", str(self.runs.resolve() / order_slug / "researcher"))])

            # 4. Invalid, missing, repeated flags, and roles with no matching engine exit 2 before calling any engine
            bad_invocations = [
                (["--engine"], ""),
                (["--engine", "bogus", "coder", "x"], ""),
                (["--engine", "agy", "--engine", "codex", "coder", "x"], ""),
                (["--engine", "agy", "--engine", "agy", "coder", "x"], ""),
                (["--run", "s1", "--run", "s2", "coder", "x"], ""),
                (["--run", "--engine", "agy", "coder", "x"], ""),
                (["--engine", "agy"], ""),
                (["--engine", "agy", "qc", "x"], "qc"),
                (["--engine", "agy", "coder", "x", "qc", "y"], "qc"),
            ]
            for bad_args, expected_err in bad_invocations:
                called = []

                def fail_if_called(entry, *args, **kwargs):
                    called.append(entry)
                    return manifest_ok, ""

                err_buf = StringIO()
                with self.subTest(bad_args=bad_args), \
                     mock.patch.dict(mod.ENGINES, {"codex": fail_if_called, "agy": fail_if_called}), \
                     mock.patch.object(sys, "argv", ["crew", *bad_args]), \
                     redirect_stderr(err_buf), \
                     self.assertRaises(SystemExit) as bad_exit:
                    mod.main()
                self.assertEqual(bad_exit.exception.code, 2)
                self.assertEqual(called, [])
                self.assertTrue(err_buf.getvalue().strip())
                if expected_err:
                    self.assertIn(expected_err, err_buf.getvalue())

    def test_search_flags_and_local_override(self):
        os.environ["CODEX_HOME"] = str(write_provider_config(self.tmp / "codex").parent)
        fake = self.tmp / "company"
        fake.mkdir()
        (fake / "workers.json").symlink_to(COMPANY_DIR / "workers.json")
        (fake / "workers.local.json").write_text(json.dumps({"researcher": {
            "web_search": "live", "output": "other", "dept": "engineering"}}))
        with load_crew_module(fake, self.runs) as crew:
            researcher = crew.workers()["researcher"]
            self.assertEqual((researcher["web_search"], researcher["output"], researcher["dept"]),
                             ("cached", "runs", "product"))
        commands = []
        def invoke(cmd, **kwargs):
            commands.append(cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text("{}")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(self.crew.subprocess, "run", side_effect=invoke):
            for role, spec in self.crew.workers().items():
                entry = {"model": "test"}
                if "web_search" in spec:
                    entry["web_search"] = spec["web_search"]
                with redirect_stderr(StringIO()) as normal_err:
                    self.crew.run_codex(entry, "brief", "schema", str(self.tmp), [], 10)
                self.assertEqual(normal_err.getvalue(), "")
                cmd = commands[-1]
                config = worker_config(cmd)
                self.assertEqual(config["model_provider"], "huynhhao-server", role)
                self.assertEqual(config["model_providers"]["huynhhao-server"]["base_url"], ENDPOINT, role)
                self.assertIn("--ignore-user-config", cmd)
                self.assertIn("--ignore-rules", cmd)
                self.assertEqual(cmd.count("--web-search"), 1)
                self.assertEqual(
                    cmd[cmd.index("--web-search"):cmd.index("--web-search") + 2],
                    ["--web-search", "cached"] if role == "researcher" else ["--web-search", "disabled"],
                )
            with redirect_stderr(StringIO()) as disabled_err:
                self.crew.run_codex({"model": "test", "web_search": "disabled"}, "brief", "schema", str(self.tmp), [], 10)
            self.assertEqual(disabled_err.getvalue(), "")
            self.assertEqual(
                commands[-1][commands[-1].index("--web-search"):commands[-1].index("--web-search") + 2],
                ["--web-search", "disabled"],
            )
            with redirect_stderr(StringIO()) as warning:
                self.crew.run_codex({"model": "test", "web_search": "live"}, "brief", "schema", str(self.tmp), [], 10)
            self.assertIn("unsupported web_search", warning.getvalue())
            cmd = commands[-1]
            self.assertEqual(cmd.count("--web-search"), 1)
            self.assertEqual(cmd[cmd.index("--web-search"):cmd.index("--web-search") + 2], ["--web-search", "disabled"])

    def test_review_round_limit_sanitizes_pii_without_dropping_limit(self):
        from lib import run_ledger

        ledger = run_ledger.RunLedger(self.runs / "ledger.sqlite")
        secret_repo = self.tmp / "client-0912345678-sk-proj-1234567890abcdef1234"
        ledger.ensure_run("ops-pii", kind="moretech_ops", repo_path=str(secret_repo), title="ops-pii")
        task_id = "DOC-0987654321"
        for pid in (101, 102, 103):
            ledger.record_task_start("ops-pii", task_id, "business_reviewer")
            aid = ledger.record_attempt_start("ops-pii", task_id, "codex", "m1", pid=pid)
            ledger.record_attempt_finish(aid, "ok")

        res = ledger.review_round_limit("ops-pii", "business_reviewer", task_id, False)
        self.assertEqual(res["rounds"], 3)
        self.assertIsNotNone(res["gate_id"])
        gate = ledger.get_gate(res["gate_id"])
        self.assertEqual(gate["task_id"], task_id)
        self.assertEqual(ledger.get_task("ops-pii", task_id)["task_id"], task_id)
        self.assertNotIn("0987654321", gate["title"])
        self.assertIn("[REDACTED:vn_phone]", gate["title"])
        self.assertNotIn("0912345678", gate["repo_or_channel"])
        self.assertNotIn("sk-proj-1234567890abcdef1234", gate["repo_or_channel"])
        self.assertEqual(ledger.review_round_limit("ops-pii", "business_reviewer", "DOC-0911223344", False)["rounds"], 0)

    def test_department_symlinks_install_and_uninstall(self):
        home, env = self.gemini_install_environment()
        source = (REPO_DIR / "install.sh").read_text().split("<<'PY'\n")[2].split("\nPY\n")[0]
        result = subprocess.run([sys.executable, "-I", "-", str(REPO_DIR), str(home), "apply", "1", "1", "1"],
                                input=source, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        departments = ("engineering", "marketing", "agency")
        links = [home / parent / name for parent in (".claude/skills", ".gemini/config/skills")
                 for name in departments]
        for link in links:
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), (REPO_DIR / "skills" / link.name).resolve())
        for name in departments:
            self.assertFalse(os.path.lexists(home / ".codex/skills" / name))
            self.assertTrue((home / ".claude/company/skills" / name / "SKILL.md").samefile(
                REPO_DIR / "skills" / name / "SKILL.md"))
        removed = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh"), "--yes"],
                                 env=env, capture_output=True, text=True)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        for link in links:
            self.assertFalse(link.is_symlink())

    def test_cooldown_parsing_and_half_open_circuit_breaker(self):
        with mock.patch.dict(os.environ, {"CREW_COOLDOWN": "15m"}):
            self.assertEqual(self.crew.parse_cooldown_seconds("SyntaxError: invalid syntax"), 0)
            self.assertEqual(
                self.crew.parse_cooldown_seconds("ERROR: You’ve hit your usage limit. Upgrade to Pro"),
                900,
            )
            self.assertEqual(
                self.crew.parse_cooldown_seconds("Individual quota reached. Resets in 1h2m3s."),
                3723,
            )
            # Capped at 4h (14400s)
            self.assertEqual(
                self.crew.parse_cooldown_seconds("Individual quota reached. Resets in 9h0m0s."),
                14400,
            )

        now = 1_800_000_000.0
        chain = [
            {"engine": "codex", "model": "gpt-6-astra"},
            {"engine": "agy", "model": "gemini-4-hydrogen-high"},
        ]
        self.crew.record_cooldown("codex/gpt-6-astra", 600, "usage limit", now=now)
        ordered = self.crew.order_chain_with_cooldowns(chain, "coder", {"id": "t1"}, now=now + 10)
        self.assertEqual(ordered, [{"engine": "agy", "model": "gemini-4-hydrogen-high"}])

        # Half-open probe when all entries are cooled down -> picks soonest expiry
        self.crew.record_cooldown("agy/gemini-4-hydrogen-high", 1200, "quota reached", now=now)
        probe = self.crew.order_chain_with_cooldowns(chain, "coder", {"id": "t2"}, now=now + 10)
        self.assertEqual(probe, [{"engine": "codex", "model": "gpt-6-astra"}])

        self.crew.clear_cooldown("codex/gpt-6-astra")
        after_clear = self.crew.order_chain_with_cooldowns(chain, "coder", {"id": "t3"}, now=now + 10)
        self.assertEqual(after_clear, [{"engine": "codex", "model": "gpt-6-astra"}])

    def test_extract_scope_files_and_parallel_git_isolation(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "b.tsx").write_text("export const B = 1;\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.py", "b.tsx"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

        brief = "Task T1. Goal: update backend. Files: a.py, tests/test_a.py. Acceptance: pass. Test: pytest"
        scoped = self.crew.extract_scope_files(brief, str(repo))
        self.assertEqual(scoped, ["a.py", "tests/test_a.py"])

        # Simulate sibling task editing b.tsx while T1 fails on codex without touching a.py -> T1 MUST fallback to agy!
        workers = json.loads((COMPANY_DIR / "workers.json").read_text(encoding="utf-8"))
        chains = {"code": [{"engine": "codex", "model": "m1"}, {"engine": "agy", "model": "m2"}]}

        def fake_codex(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
            # Sibling modified b.tsx concurrently, NOT a.py
            (Path(cwd) / "b.tsx").write_text("export const B = 2;\n", encoding="utf-8")
            return None, self.crew.dispatch_guard.NotStarted("ERROR: You've hit your usage limit")

        def fake_agy(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
            (Path(cwd) / "a.py").write_text("x = 2\n", encoding="utf-8")
            return {
                "task_id": "T1",
                "status": "completed",
                "summary": "Updated a.py",
                "files_changed": ["a.py"],
                "tests": [{"command": "pytest", "result": "pass"}],
                "evidence": ["ok"],
                "risks": [],
                "requires_decision": False,
                "next_action": "none",
            }, ""

        old_cwd = Path.cwd()
        try:
            os.chdir(repo)
            with mock.patch.dict(self.crew.ENGINES, {"codex": fake_codex, "agy": fake_agy}):
                code, out = self.crew.run_task("coder", brief, workers, chains, parallel_count=2, slot=0)
            self.assertEqual(code, 0, out)
            self.assertIn("agy/m2", out)
            self.assertIn("manifest=ok", out)

            # Now test safety guard: if T1 itself dirties a.py before failing on Engine 1, it MUST NOT fallback!
            subprocess.run(["git", "checkout", "--", "a.py", "b.tsx"], cwd=repo, check=True)
            self.crew.clear_cooldown("codex/m1")

            def dirty_codex(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
                (Path(cwd) / "a.py").write_text("partial broken edit\n", encoding="utf-8")
                return None, "crash mid-edit"

            with mock.patch.dict(self.crew.ENGINES, {"codex": dirty_codex, "agy": fake_agy}):
                code2, out2 = self.crew.run_task("coder", brief, workers, chains, parallel_count=2, slot=1, explicit_run="dirty-scope")
            self.assertEqual(code2, 1)
            self.assertIn("files changed before failing; not falling back", out2)
        finally:
            os.chdir(old_cwd)

    def test_readonly_sandbox_and_recursion_guard(self):
        os.environ["CODEX_HOME"] = str(write_provider_config(self.tmp / "codex").parent)
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            # Write valid output file placed right after -o
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text(json.dumps({"task_id": "SEC"}), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(self.crew.subprocess, "run", side_effect=fake_run):
            self.crew.run_codex(
                {"engine": "codex", "model": "gpt-6-astra", "effort": "xhigh"},
                "audit",
                str(COMPANY_DIR / "schemas/manifest.json"),
                str(self.tmp),
                [str(self.runs)],
                60,
                readonly=True,
            )
        sb_idx = captured["cmd"].index("--sandbox") + 1
        self.assertEqual(worker_config(captured["cmd"])["model_provider"], "huynhhao-server")
        self.assertEqual(captured["cmd"][sb_idx], "read-only")
        self.assertNotIn("--add-dir", captured["cmd"])
        self.assertEqual(captured["env"].get("CREW_WORKER"), "1")

        # Recursion guard when CREW_WORKER=1 is set
        res = subprocess.run(
            [sys.executable, str(REPO_DIR / "bin/crew"), "coder", "x"],
            env={**os.environ, "CREW_WORKER": "1"},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("CREW_WORKER=1", res.stderr)

    def test_planner_write_directory_is_scoped_to_a_valid_run_slug(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.runs / "linked").symlink_to(outside, target_is_directory=True)
        (self.runs / "inside-link").symlink_to(self.runs / "myrun", target_is_directory=True)
        (self.runs / "logs").symlink_to(self.runs / "log-target", target_is_directory=True)
        (self.runs / "Ledger.sqlite-WAL").symlink_to(self.runs / "wal-target", target_is_directory=True)
        workers = self.crew.workers()
        chains = self.crew.chains()
        cases = [
            ("architect", "Spec: /tmp/company-runs/myrun/spec.md", "myrun"),
            ("strategist", f"Spec ghi vào {self.runs}/strategy/spec.md", "strategy"),
            ("architect", "Draft a plan", "fallback-run"),
            ("architect", "Use /tmp/company-runs/first/spec.md then /tmp/company-runs/second/spec.md", "first"),
            ("architect", "Use /tmp/company-runs/../spec.md then /tmp/company-runs/second/spec.md", None),
        ]
        cases.extend(
            ("architect", f"Use /tmp/company-runs/{slug}/spec.md", None)
            for slug in ("memory", "MEMORY", "Manifests", "logs", "Ledger.sqlite", "ledger.sqlite-wal",
                         "trusted_hooks.json", "cooldowns.json", "events.jsonl", "log-target", "wal-target",
                         "..", "linked", "inside-link", "has space", "x" * 81)
        )

        for role, brief, slug in cases:
            with self.subTest(brief=brief):
                engine = mock.Mock(return_value=(None, "worker stopped"))
                stderr = StringIO()
                with (
                    mock.patch.dict(self.crew.ENGINES, codex=engine, agy=engine),
                    # The planner cases deliberately plant a fake WAL symlink. Keep the ledger separate.
                    mock.patch.dict(os.environ, CREW_RUN_ID="fallback-run",
                                    CREW_LEDGER_DB=str(self.tmp / "planner-state" / "ledger.sqlite")),
                    redirect_stderr(stderr),
                ):
                    self.crew.run_task(role, brief, workers, chains, parallel_count=2)
                dirs = engine.call_args.args[4]
                if slug is None:
                    self.assertEqual(dirs, [])
                    self.assertIn("warning", stderr.getvalue())
                else:
                    allowed = self.runs / slug
                    self.assertEqual(dirs, [str(allowed)])
                    self.assertEqual(allowed.stat().st_mode & 0o777, 0o700)
                    self.assertIn(f"dưới {allowed},", engine.call_args.args[1])
                    for owned in ("trusted_hooks.json", "ledger.sqlite"):
                        self.assertFalse((self.runs / owned).is_relative_to(allowed))

    def test_marketing_gate_and_installer_without_claude(self):
        bad_post = self.tmp / "Bad_Slug.md"
        bad_post.write_text("# Only H1\n\nShort\n<img src='https://evil.example/x.png'/>\n", encoding="utf-8")
        res_bad = tools.run_marketing_gate(str(bad_post))
        self.assertEqual(res_bad["status"], "failed")
        self.assertFalse(res_bad["self_contained_passed"])

        good_post = self.tmp / "valid-seo-post.md"
        good_post.write_text(
            "slug: valid-seo-post\n"
            "description: Ban mo ta chuan SEO nam trong khoang tu nam muoi den mot tram sau muoi ky tu day du.\n\n"
            "# Tieu de chinh H1\n\n## Phan noi dung H2\n\nNoi dung an toan khong chua URL ngoai.\n",
            encoding="utf-8",
        )
        res_good = tools.run_marketing_gate(str(good_post))
        self.assertEqual(res_good["status"], "passed", res_good)

        # Verify install.sh --dry-run succeeds even when `claude` is absent from PATH (regression test for set -u bug)
        bin_shim = self.tmp / "shim_bin"
        bin_shim.mkdir()
        for tool_name in ("bash", "python3", "git", "dirname", "pwd", "uname"):
            real = subprocess.run(["which", tool_name], capture_output=True, text=True).stdout.strip()
            if real:
                (bin_shim / tool_name).symlink_to(real)
        fake_home = self.tmp / "fake_home"
        fake_home.mkdir()
        inst = subprocess.run(
            ["bash", str(REPO_DIR / "install.sh"), "--dry-run"],
            env={"HOME": str(fake_home), "PATH": str(bin_shim)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(inst.returncode, 0, inst.stderr)
        self.assertNotIn("/agents/gem-", inst.stdout)
        self.assertNotIn("/agents/Jarvis/", inst.stdout)
        self.assertNotIn("/agents/Gem-Jarvis/", inst.stdout)
        self.assertNotIn("/agents/MORETECH-Jarvis/", inst.stdout)
        self.assertNotIn("/agents/MORETECH-Gem-Jarvis/", inst.stdout)

    def gemini_install_environment(self):
        home, shim = self.tmp / "Nhà thử nghiệm 🧪", self.tmp / "bin"
        home.mkdir()
        shim.mkdir()
        for name in ("bash", "python3", "git", "dirname"):
            (shim / name).symlink_to(shutil.which(name))
        return home, {"HOME": str(home), "PATH": str(shim)}

    def configure_gemini(self, home, repo=REPO_DIR):
        # Execute the actual configure_files Python body without pip/MCP registration (offline).
        source = (REPO_DIR / "install.sh").read_text()
        body = source.split("<<'PY'\n")[2].split("\nPY\n")[0]
        result = subprocess.run(
            [sys.executable, "-I", "-", str(repo), str(home), "apply", "0", "0", "1"],
            input=body, capture_output=True, text=True, timeout=20,
        )
        return result

    def agent_frontmatter(self, path):
        start, header, body = path.read_text().split("---\n", 2)
        self.assertEqual(start, "")
        # Use an installed YAML parser, including macOS Ruby/Psych when PyYAML is absent.
        if importlib.util.find_spec("yaml"):
            import yaml
            fields = yaml.safe_load(header)
        else:
            ruby = shutil.which("ruby")
            self.assertIsNotNone(ruby, "YAML validation requires existing PyYAML or Ruby/Psych")
            parsed = subprocess.run([ruby, "-ryaml", "-rjson", "-e",
                                     "puts JSON.generate(YAML.safe_load(STDIN.read))"],
                                    input=header, capture_output=True, text=True, timeout=20)
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
            fields = json.loads(parsed.stdout)
        self.assertIsInstance(fields, dict)
        return fields, body

    def agent_snapshot(self, agents):
        return {p.relative_to(agents): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                for p in agents.rglob("*") if p.is_file() and not p.is_symlink()}

    def gemini_source_repository(self):
        repo = self.tmp / "source"
        (repo / "company").mkdir(parents=True)
        for name in ("bin", "skills", "claude-md", "requirements.txt"):
            (repo / name).symlink_to(REPO_DIR / name, target_is_directory=(REPO_DIR / name).is_dir())
        for name in ("chains.json", "contract.md", "dispatcher.md", "gemini-dispatcher.md",
                     "moretech-dispatcher.md", "moretech-gemini-dispatcher.md",
                     "tools.py", "mcp_server.py", "cockpit_mcp.py", "schemas", "lib"):
            (repo / "company" / name).symlink_to(COMPANY_DIR / name,
                                               target_is_directory=(COMPANY_DIR / name).is_dir())
        return repo

    def test_gemini_yaml_special_characters_large_prompt_and_empty_roles(self):
        home, _ = self.gemini_install_environment()
        repo = self.gemini_source_repository()
        workers = repo / "company/workers.json"
        description = 'Kỹ thuật: "trích dẫn" # 🧪\nDòng hai: [null, true] \\ đường dẫn'
        prompt = "Kiểm tra tiếng Việt 🧪\n" * 4096
        workers.write_text(json.dumps({"zeta": {"description": description, "prompt": prompt, "chain": "fast"},
                                       "alpha": {"description": "A: B", "prompt": "Read", "chain": "review",
                                                 "readonly": True}}, ensure_ascii=False))
        installed = self.configure_gemini(home, repo)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        agents = home / ".gemini/config/agents"
        fields, body = self.agent_frontmatter(agents / "gem-zeta/agent.md")
        self.assertEqual(fields["description"], description)
        self.assertIn(prompt, body)
        self.assertEqual(fields["model"], "flash")
        self.assertLess(installed.stdout.index("gem-alpha/agent.md"), installed.stdout.index("gem-zeta/agent.md"))
        snapshot = self.agent_snapshot(agents)
        workers.write_text("{}")
        repeated = self.configure_gemini(home, repo)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(self.agent_snapshot(agents), snapshot, "Removed roles must remain until uninstall")
        empty_home = self.tmp / "empty-home"
        empty_home.mkdir()
        empty = self.configure_gemini(empty_home, repo)
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual({p.parent.name for p in (empty_home / ".gemini/config/agents").glob("*/agent.md")},
                         {"Jarvis", "Gem-Jarvis", "MORETECH-Jarvis", "MORETECH-Gem-Jarvis"})

    def test_gemini_invalid_workers_fail_before_writing(self):
        home, _ = self.gemini_install_environment()
        repo = self.gemini_source_repository()
        workers = repo / "company/workers.json"
        valid = {"description": "Role: QA", "prompt": "Check", "chain": "code"}
        invalid = [[], None, {"../escape": valid}, {"": valid}, {"vai-trò": valid}, {"qa": []}]
        invalid += [{"qa": {**valid, key: value}} for key, values in (
            ("description", ("", " ", None, 0)), ("prompt", ("", "\n", [], -1)),
            ("chain", ("", "unknown", None, 0, -1)), ("readonly", (None, "true", 0, 1)),
        ) for value in values]
        for value in invalid:
            with self.subTest(value=value):
                workers.write_text(json.dumps(value))
                result = self.configure_gemini(home, repo)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Error:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(list(home.iterdir()), [])
        for raw in ("", "{truncated"):
            with self.subTest(raw=raw):
                workers.write_text(raw)
                result = self.configure_gemini(home, repo)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Error:", result.stderr)
                self.assertEqual(list(home.iterdir()), [])

    def test_gemini_shell_refuses_unowned_files_and_symlinks(self):
        home, env = self.gemini_install_environment()
        self.assertIsNotNone(shutil.which("agy"), "Real agy is required to verify installer detection")
        (Path(env["PATH"]) / "agy").symlink_to(shutil.which("agy"))
        target = self.tmp / "owned.md"
        target.write_text("Generated by agent-company install.sh\nKeep this symlink target\n")
        bad_repo = self.gemini_source_repository()
        (bad_repo / "company/workers.json").symlink_to(COMPANY_DIR / "workers.json")
        (bad_repo / "company/moretech-dispatcher.md").unlink()
        (bad_repo / "company/moretech-dispatcher.md").write_text(
            "only Jarvis without the run flag", encoding="utf-8"
        )
        bad_home = self.tmp / "bad-home-missing-run"
        bad_home.mkdir()
        bad_res = self.configure_gemini(bad_home, bad_repo)
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("Error:", bad_res.stderr)
        self.assertEqual(list(bad_home.iterdir()), [])

        (bad_repo / "company/moretech-dispatcher.md").write_text(
            "only crew --run without the dispatcher name", encoding="utf-8"
        )
        ok_home = self.tmp / "ok-home-no-dispatcher-name"
        ok_home.mkdir()
        ok_res = self.configure_gemini(ok_home, bad_repo)
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
        generated_mg = (ok_home / ".gemini/config/agents/MORETECH-Gem-Jarvis/agent.md").read_text()
        self.assertIn("crew --engine agy --run", generated_mg)
        self.assertNotIn("crew --run", generated_mg)

        for name in ("Jarvis", "Gem-Jarvis", "MORETECH-Jarvis", "MORETECH-Gem-Jarvis", "gem-coder"):
            path = home / f".gemini/config/agents/{name}/agent.md"
            path.parent.mkdir(parents=True)
            for linked in (False, True):
                with self.subTest(name=name, linked=linked):
                    path.symlink_to(target) if linked else path.write_text("User-owned agent\n")
                    result = subprocess.run(["bash", str(REPO_DIR / "install.sh"), "--yes"],
                                            env=env, capture_output=True, text=True, timeout=20)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("was not generated by agent-company", result.stderr)
                    self.assertFalse((home / ".claude").exists(), "Validation must precede all writes")
                    self.assertEqual(path.is_symlink(), linked)
                    self.assertEqual(path.read_text(), target.read_text() if linked else "User-owned agent\n")
                    path.unlink()
        self.assertEqual(target.read_text(), "Generated by agent-company install.sh\nKeep this symlink target\n")

    def test_gemini_readonly_directory_reports_io_failure_without_losing_file(self):
        home, _ = self.gemini_install_environment()
        installed = self.configure_gemini(home)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        coder = home / ".gemini/config/agents/gem-coder/agent.md"
        customized = coder.read_bytes() + b"\nCustomization\n"
        coder.write_bytes(customized)
        coder.parent.chmod(0o500)
        try:
            result = self.configure_gemini(home)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Permission denied", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(coder.read_bytes(), customized)
            self.assertEqual(list(coder.parent.iterdir()), [coder])
        finally:
            coder.parent.chmod(0o700)

    def test_gemini_generated_agents_and_crew_compatibility(self):
        home, _ = self.gemini_install_environment()
        installed = self.configure_gemini(home)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        agents = home / ".gemini/config/agents"
        workers = json.loads((COMPANY_DIR / "workers.json").read_text())
        self.assertEqual(len(workers), 25)
        workers = native_workers(workers)
        self.assertEqual(len(workers), 15)
        self.assertEqual({p.parent.name for p in agents.glob("*/agent.md")},
                         {"Jarvis", "Gem-Jarvis", "MORETECH-Jarvis",
                          "MORETECH-Gem-Jarvis"} | {f"gem-{r}" for r in workers})
        models = {"think": "pro", "review": "pro", "ui": "pro", "code": "flash", "fast": "flash"}
        allowed = {"read_file", "edit_file", "write_file", "run_command", "send_message",
                   "invoke_subagent", "manage_subagents"}
        for role, worker in workers.items():
            with self.subTest(role=role):
                fields, body = self.agent_frontmatter(agents / f"gem-{role}/agent.md")
                readonly = worker.get("readonly", False)
                expected_tools = (["read_file", "run_command", "send_message"] if readonly else
                                  ["read_file", "edit_file", "write_file", "run_command", "send_message"])
                self.assertEqual(fields, {"name": f"gem-{role}", "description": worker["description"],
                                          "tools": expected_tools, "model": models[worker["chain"]],
                                          "subagent": True, "mainAgent": False, "commandExecutionPolicy": "sandbox"})
                self.assertLessEqual(set(fields["tools"]), allowed)
                self.assertIs(fields["subagent"], True)
                self.assertIs(fields["mainAgent"], False)
                contract = (COMPANY_DIR / "contract.md").read_text()
                self.assertIn(contract, body)
                self.assertIn(worker["prompt"], body)
                self.assertLess(body.index(contract), body.index(worker["prompt"]))
                schema = "architect.json" if role == "architect" else "manifest.json"
                self.assertIn(f"~/.claude/company/schemas/{schema}", body)
                self.assertLess(body.index(worker["prompt"]), body.rindex(f"schemas/{schema}"))
                self.assertIn("DUY NHẤT một dòng JSON Handoff Manifest", body)
                self.assertEqual("cấm ghi/sửa bất kỳ file nào" in body, readonly)
                self.assertIn("Generated by agent-company install.sh", body)
        gemini = (agents / "Gem-Jarvis/agent.md").read_text()
        fields, _ = self.agent_frontmatter(agents / "Gem-Jarvis/agent.md")
        self.assertEqual(fields, {
            "name": "Gem-Jarvis",
            "description": "Điều phối team Gemini-only (subagent native gem-*); dùng khi người dùng nhắc "
                           "Gem-Jarvis / gemini team / team Gemini.",
            "tools": ["read_file", "run_command", "invoke_subagent", "send_message", "manage_subagents"],
            "commandExecutionPolicy": "auto", "subagent": True,
        })
        self.assertLessEqual(set(fields["tools"]), allowed)
        self.assertIn("name: Gem-Jarvis\n", gemini)
        self.assertIn("tools: [read_file, run_command, invoke_subagent, send_message, manage_subagents]\n", gemini)
        self.assertIn("commandExecutionPolicy: auto\nsubagent: true\n---\n", gemini)
        self.assertIn("Antigravity Gemini team: agy --agent Gem-Jarvis -->\n", gemini)
        self.assertTrue(gemini.endswith((COMPANY_DIR / "gemini-dispatcher.md").read_text()))
        self.assertIn("crew --engine agy --run", gemini)
        self.assertNotIn("quota Codex", gemini)
        crew = (agents / "Jarvis/agent.md").read_text()
        fields, _ = self.agent_frontmatter(agents / "Jarvis/agent.md")
        self.assertLessEqual(set(fields["tools"]), allowed)
        self.assertEqual(crew, "---\nname: Jarvis\ndescription: Điều phối team worker crew (Codex/Antigravity) "
                         "cho việc code, marketing, sản phẩm, kinh doanh, vận hành và quảng cáo; không tự code. Giao cho agent này khi người dùng nhắc Jarvis, crew hoặc các phòng ban này.\n"
                         "tools:\n  - read_file\n  - run_command\ncommandExecutionPolicy: auto\nsubagent: true\n---\n"
                         "<!-- Generated by agent-company install.sh. Antigravity as dispatcher: "
                         "agy --agent Jarvis -->\n" + (COMPANY_DIR / "dispatcher.md").read_text())
        moretech = (agents / "MORETECH-Jarvis/agent.md").read_text()
        fields, _ = self.agent_frontmatter(agents / "MORETECH-Jarvis/agent.md")
        self.assertEqual(fields, {
            "name": "MORETECH-Jarvis",
            "description": "Điều phối việc của shop MORETECH: báo giá, chăm sóc khách, gia hạn, báo cáo, "
                           "giá bán, SOP, pháp lý, quảng cáo và nội dung; chỉ soạn nháp chờ duyệt. "
                           "Dùng khi chủ shop chọn trực tiếp tác nhân này.",
            "tools": ["read_file", "write_file", "run_command"],
            "commandExecutionPolicy": "auto", "subagent": False,
        })
        self.assertLessEqual(set(fields["tools"]), allowed)
        self.assertIn("name: MORETECH-Jarvis\n", moretech)
        self.assertIn("tools: [read_file, write_file, run_command]\n", moretech)
        self.assertIn("commandExecutionPolicy: auto\nsubagent: false\n---\n", moretech)
        self.assertIn("MORETECH shop team: agy --agent MORETECH-Jarvis -->\n", moretech)
        moretech_body = (COMPANY_DIR / "moretech-dispatcher.md").read_text()
        self.assertTrue(moretech.endswith(moretech_body))
        for required_phrase in (
            "write_file",
            "không lưu qua lệnh shell",
            "owner_approved",
            "crew gate resolve",
            "-research",
            "Bảng đối chiếu mã không ghi ra file",
        ):
            self.assertIn(required_phrase, moretech)
        for forbidden_mcp in ("_upsert", "_toggle", "stage_", "rollback", "import_batch"):
            self.assertNotIn(forbidden_mcp, moretech)

        moretech_gemini = (agents / "MORETECH-Gem-Jarvis/agent.md").read_text()
        fields, _ = self.agent_frontmatter(agents / "MORETECH-Gem-Jarvis/agent.md")
        self.assertEqual(fields, {
            "name": "MORETECH-Gem-Jarvis",
            "description": "Như MORETECH-Jarvis nhưng chỉ dùng quota Gemini: mọi worker của shop MORETECH "
                           "chạy bằng Gemini, không dùng Codex; chỉ soạn nháp chờ duyệt. "
                           "Dùng khi chủ shop chọn trực tiếp tác nhân này.",
            "tools": ["read_file", "write_file", "run_command"],
            "commandExecutionPolicy": "auto", "subagent": False,
        })
        self.assertLessEqual(set(fields["tools"]), allowed)
        for forbidden_tool in ("invoke_subagent", "send_message", "manage_subagents"):
            self.assertNotIn(forbidden_tool, fields["tools"])
        self.assertIn("name: MORETECH-Gem-Jarvis\n", moretech_gemini)
        self.assertIn("tools: [read_file, write_file, run_command]\n", moretech_gemini)
        self.assertIn("commandExecutionPolicy: auto\nsubagent: false\n---\n", moretech_gemini)
        self.assertIn("MORETECH Gemini team: agy --agent MORETECH-Gem-Jarvis -->\n", moretech_gemini)
        moretech_gemini_head = (COMPANY_DIR / "moretech-gemini-dispatcher.md").read_text()
        moretech_gemini_base = moretech_body.replace("crew --run", "crew --engine agy --run")
        self.assertTrue(moretech_gemini.endswith(moretech_gemini_head + moretech_gemini_base))
        self.assertIn("Jarvis", moretech_gemini)
        self.assertNotIn("crew --run", moretech_gemini)
        for required_phrase in (
            "write_file",
            "không lưu qua lệnh shell",
            "owner_approved",
            "crew gate resolve",
            "-research",
            "Bảng đối chiếu mã không ghi ra file",
        ):
            self.assertIn(required_phrase, moretech_gemini)
        for forbidden_mcp in ("_upsert", "_toggle", "stage_", "rollback", "import_batch"):
            self.assertNotIn(forbidden_mcp, moretech_gemini)

    def test_gemini_backups_ownership_and_uninstall(self):
        home, env = self.gemini_install_environment()
        installed = self.configure_gemini(home)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        agents = home / ".gemini/config/agents"
        coder = agents / "gem-coder/agent.md"
        original = coder.read_bytes()
        snapshot = self.agent_snapshot(agents)
        repeated = self.configure_gemini(home)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(self.agent_snapshot(agents), snapshot)
        self.assertEqual(list(agents.rglob("*.bak-*")), [])
        coder.write_bytes(original + b"\nLocal customization\n")
        updated = self.configure_gemini(home)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(coder.read_bytes(), original)
        backups = list(coder.parent.glob("agent.md.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original + b"\nLocal customization\n")
        coder.write_text("User-owned agent\n")
        refused = self.configure_gemini(home)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("was not generated by agent-company", refused.stderr)
        self.assertEqual(coder.read_text(), "User-owned agent\n")
        dispatcher = agents / "Gem-Jarvis/agent.md"
        dispatcher.write_text("Điều phối riêng: không có marker\n")
        empty = agents / "gem-empty/agent.md"
        empty.parent.mkdir()
        empty.touch()
        unrelated = agents / "personal/agent.md"
        unrelated.parent.mkdir()
        unrelated.write_bytes(original)
        note = agents / "gem-qa/keep.txt"
        note.write_text("Keep this user file\n")
        stale = agents / "gem-retired/agent.md"
        stale.parent.mkdir()
        stale.write_bytes(original)
        old_generated = agents / "crew-dispatcher/agent.md"
        old_generated.parent.mkdir()
        old_generated.write_bytes(original)
        linked = agents / "gem-linked/agent.md"
        linked.parent.mkdir()
        linked.symlink_to(stale)
        directory_link = agents / "gem-linked-directory"
        directory_link.symlink_to(coder.parent, target_is_directory=True)
        self.assertTrue((agents / "MORETECH-Jarvis/agent.md").exists())
        self.assertTrue((agents / "MORETECH-Gem-Jarvis/agent.md").exists())
        snapshot = self.agent_snapshot(agents)
        preview = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh"), "--dry-run"],
                                 env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(str(stale), preview.stdout)
        self.assertIn(str(old_generated), preview.stdout)
        self.assertIn(str(agents / "MORETECH-Jarvis/agent.md"), preview.stdout)
        self.assertIn(str(agents / "MORETECH-Gem-Jarvis/agent.md"), preview.stdout)
        self.assertTrue(stale.exists())
        self.assertEqual(self.agent_snapshot(agents), snapshot)
        removed = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh"), "--yes"],
                                 env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse((agents / "crew-dispatcher").exists())
        self.assertFalse((agents / "MORETECH-Jarvis").exists())
        self.assertFalse((agents / "MORETECH-Gem-Jarvis").exists())
        self.assertEqual({p.name for p in agents.iterdir()},
                         {"gem-coder", "gem-linked", "gem-linked-directory", "Gem-Jarvis",
                          "gem-empty", "personal", "gem-qa"})
        self.assertEqual(coder.read_text(), "User-owned agent\n")
        self.assertEqual(dispatcher.read_text(), "Điều phối riêng: không có marker\n")
        self.assertEqual(empty.read_bytes(), b"")
        self.assertEqual(unrelated.read_bytes(), original)
        self.assertEqual(note.read_text(), "Keep this user file\n")
        self.assertTrue(backups[0].exists())
        self.assertTrue(linked.is_symlink())
        self.assertTrue(directory_link.is_symlink())
        snapshot = self.agent_snapshot(agents)
        repeated = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh"), "--yes"],
                                  env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(self.agent_snapshot(agents), snapshot)

    def test_codex_legacy_profile_migration_backups_generated_and_keeps_custom(self):
        home, _ = self.gemini_install_environment()
        old = home / ".codex/crew.config.toml"
        old.parent.mkdir()
        body = (REPO_DIR / "install.sh").read_text().split("<<'PY'\n")[2].split("\nPY\n")[0]
        generated = b"# Generated by agent-company install.sh\nOld profile\n"
        for content in (generated, b"Custom profile\x00\xff\n"):
            old.write_bytes(content)
            for mode in ("dry-run", "apply"):
                result = subprocess.run([sys.executable, "-I", "-", str(REPO_DIR), str(home), mode,
                                         "0", "1", "0"], input=body, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                if mode == "dry-run":
                    self.assertEqual(old.read_bytes(), content)
                    self.assertEqual(str(old) in result.stdout, content == generated)
                    self.assertEqual(len(list(old.parent.glob("crew.config.toml.bak-*"))), int(content != generated))
            if content == generated:
                self.assertFalse(old.exists())
                backups = list(old.parent.glob("crew.config.toml.bak-*"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_bytes(), content)
                self.assertTrue((old.parent / "Jarvis.config.toml").is_file())
            else:
                self.assertEqual(old.read_bytes(), content)

    def test_gemini_legacy_dispatcher_migration_backups_generated_and_keeps_custom(self):
        home, env = self.gemini_install_environment()
        self.assertIsNotNone(shutil.which("agy"), "Real agy is required to verify installer detection")
        (Path(env["PATH"]) / "agy").symlink_to(shutil.which("agy"))
        agents = home / ".gemini/config/agents"
        old_generated = agents / "crew-dispatcher/agent.md"
        old_generated.parent.mkdir(parents=True)
        generated_bytes = b"<!-- Generated by agent-company install.sh -->\nOld generated dispatcher\n"
        old_generated.write_bytes(generated_bytes)
        old_custom = agents / "gemini-dispatcher/agent.md"
        old_custom.parent.mkdir(parents=True)
        custom_bytes = b"---\nname: gemini-dispatcher\n---\nCustom user prompt\n"
        old_custom.write_bytes(custom_bytes)

        snapshot = self.agent_snapshot(agents)
        dry = subprocess.run(["bash", str(REPO_DIR / "install.sh"), "--dry-run"],
                             env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(str(old_generated), dry.stdout)
        self.assertEqual(self.agent_snapshot(agents), snapshot)

        applied = self.configure_gemini(home)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertFalse(old_generated.exists())
        backups = list(old_generated.parent.glob("agent.md.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), generated_bytes)
        self.assertEqual(old_custom.read_bytes(), custom_bytes)
        for name in ("Jarvis", "Gem-Jarvis", "MORETECH-Jarvis", "MORETECH-Gem-Jarvis"):
            self.assertTrue((agents / f"{name}/agent.md").is_file())

    def test_gemini_shell_install_offline_dependency_failure_and_uninstall(self):
        home, env = self.gemini_install_environment()
        self.assertIsNotNone(shutil.which("agy"), "Real agy is required to verify installer detection")
        (Path(env["PATH"]) / "agy").symlink_to(shutil.which("agy"))
        venv = home / ".claude/company/.venv"
        subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(venv)],
                       capture_output=True, text=True, check=True, timeout=20)
        site = subprocess.run([str(venv / "bin/python"), "-I", "-c",
                               "import sysconfig; print(sysconfig.get_path('purelib'))"],
                              capture_output=True, text=True, check=True, timeout=20)
        # Reuse real installed pip; no packages are installed, downloaded or mocked.
        pip = importlib.util.find_spec("pip")
        self.assertIsNotNone(pip, "Existing pip is required for the offline dependency failure test")
        (Path(site.stdout.strip()) / "pip").symlink_to(Path(pip.origin).parent, target_is_directory=True)
        env.update(PIP_NO_INDEX="1", PIP_DRY_RUN="1", PIP_NO_CACHE_DIR="1",
                   PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_CONFIG_FILE=os.devnull, PIP_NO_INPUT="1")
        agents = home / ".gemini/config/agents"
        snapshot = None
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = subprocess.run(["bash", str(REPO_DIR / "install.sh"), "--yes"],
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0, "Missing offline dependencies must fail honestly")
                self.assertIn("No matching distribution found for mcp==", result.stderr)
                self.assertNotIn("Install complete.", result.stdout)
                workers = native_workers(json.loads((COMPANY_DIR / "workers.json").read_text()))
                self.assertEqual({p.parent.name for p in agents.glob("*/agent.md")},
                                 {"Jarvis", "Gem-Jarvis", "MORETECH-Jarvis",
                                  "MORETECH-Gem-Jarvis"} | {f"gem-{r}" for r in workers})
                if snapshot is not None:
                    self.assertEqual(self.agent_snapshot(agents), snapshot)
                snapshot = self.agent_snapshot(agents)
        removed = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh"), "--yes"],
                                 env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(list(agents.iterdir()), [])

    def test_cockpit_mcp_reaches_only_jarvis_and_switching_asks(self):
        home = self.tmp / "home"
        home.mkdir()
        cockpit = self.tmp / "Cockpit Tools.app" / "cockpit cli"
        cockpit.parent.mkdir()
        cockpit.touch()
        # An agent's mcpServers hides Antigravity's global servers unless it names them too.
        config = home / ".gemini/config"
        (config / "plugins/docs").mkdir(parents=True)
        (config / "mcp_config.json").write_text(json.dumps({"mcpServers": {
            "chrome-devtools": {"command": "npx", "env": {"TOKEN": "must-not-leak"}},
            "cockpit-tools": {"command": "x"}, "off": {"command": "x", "disabled": True}}}))
        (config / "plugins/docs/mcp_config.json").write_text(json.dumps({"mcpServers": {"api": {"url": "https://x.test"}}}))
        body = (REPO_DIR / "install.sh").read_text().split("<<'PY'\n")[2].split("\nPY\n")[0]
        for path, present in ((str(cockpit), True), (str(self.tmp / "missing"), False)):
            result = subprocess.run([sys.executable, "-I", "-", str(REPO_DIR), str(home), "apply", "0", "1", "1", path],
                                    input=body, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            codex = tomllib.loads((home / ".codex/Jarvis.config.toml").read_text())
            servers = codex.get("mcp_servers", {})
            self.assertEqual(list(servers), ["cockpit-tools"] if present else [])
            agents = {p.parent.name: self.agent_frontmatter(p)[0].get("mcpServers")
                      for p in (home / ".gemini/config/agents").glob("*/agent.md")}
            self.assertEqual({name for name, value in agents.items() if value},
                             {"Jarvis", "Gem-Jarvis"} if present else set())
            if present:
                server = servers["cockpit-tools"]
                company = home / ".claude/company"
                self.assertEqual((server["command"], server["args"]),
                                 (str(company / ".venv/bin/python"), ["-I", str(company / "cockpit_mcp.py"), path]))
                self.assertEqual(server["default_tools_approval_mode"], "writes")
                self.assertEqual(list(server["tools"]), ["refresh_account_quota"])
                self.assertIn("switch_account", server["enabled_tools"])
                self.assertEqual(agents["Jarvis"], [
                    {"name": "chrome-devtools"}, {"name": "docs_api"},
                    {"name": "cockpit-tools", "command": server["command"],
                     "args": server["args"], "enabledTools": server["enabled_tools"]}])
                self.assertEqual(agents["Gem-Jarvis"], agents["Jarvis"])

    def test_cockpit_relay_releases_held_replies(self):
        cli = self.tmp / "cockpit"
        cli.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""
            import json, sys
            held = None
            for line in sys.stdin:  # like Cockpit 1.6.9: a reply leaves only when the next line arrives
                if held:
                    print(held, flush=True)
                held = line.strip() and json.dumps({"id": json.loads(line)["id"], "result": sys.argv[1]})
        """))
        cli.chmod(0o755)
        relay = subprocess.Popen([sys.executable, "-I", str(COMPANY_DIR / "cockpit_mcp.py"), str(cli)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        watchdog = threading.Timer(10, relay.kill)
        watchdog.start()
        try:
            for number in (0, 1):
                relay.stdin.write(json.dumps({"id": number, "method": "tools/list"}) + "\n")
                relay.stdin.flush()
                self.assertEqual(json.loads(relay.stdout.readline() or "{}"), {"id": number, "result": "mcp"})
            relay.stdin.close()
            self.assertEqual(relay.wait(timeout=5), 0)
        finally:
            watchdog.cancel()
            relay.kill()
            relay.wait()
            relay.stdout.close()

    def test_gemini_installer_dry_run(self):
        home, env = self.gemini_install_environment()
        self.assertIsNotNone(shutil.which("agy"), "Real agy is required to verify installer detection")
        (Path(env["PATH"]) / "agy").symlink_to(shutil.which("agy"))
        result = subprocess.run(["bash", str(REPO_DIR / "install.sh"), "--dry-run"],
                                env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        workers = native_workers(json.loads((COMPANY_DIR / "workers.json").read_text()))
        for name in ["Gem-Jarvis", "MORETECH-Jarvis", "MORETECH-Gem-Jarvis", "Jarvis"] + [f"gem-{r}" for r in workers]:
            self.assertIn(str(home / f".gemini/config/agents/{name}/agent.md"), result.stdout)
        self.assertIn("agy --agent Jarvis", result.stdout)
        self.assertIn("agy --agent Gem-Jarvis", result.stdout)
        self.assertIn("agy --agent MORETECH-Jarvis", result.stdout)
        self.assertIn("agy --agent MORETECH-Gem-Jarvis", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_tools_cli_worktrees_and_install_lib_symlink(self):
        # 1. Verify tools.py CLI works for create/list/reclaim/cleanup_task_worktree
        repo = self.tmp / "cli_wt_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        (repo / "a.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

        def run_tool(tool_name, payload):
            res = subprocess.run(
                [sys.executable, "-B", str(COMPANY_DIR / "tools.py"), tool_name, json.dumps(payload)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, f"{tool_name} failed: {res.stdout} {res.stderr}")
            return json.loads(res.stdout)

        created = run_tool("create_task_worktree", {"task_id": "CLI-T1", "repo_path": str(repo)})
        self.assertEqual(created["status"], "success")
        wt_path = Path(created["worktree_path"])
        self.assertTrue(wt_path.is_dir())

        listed = run_tool("list_task_worktrees", {"repo_path": str(repo)})
        self.assertEqual(listed["status"], "success")
        self.assertEqual([w["task_id"] for w in listed["worktrees"]], ["CLI-T1"])

        reclaimed_dry = run_tool(
            "reclaim_task_worktrees",
            {"repo_path": str(repo), "max_age_hours": 0.0, "dry_run": True},
        )
        self.assertTrue(reclaimed_dry["dry_run"])
        self.assertEqual([c["task_id"] for c in reclaimed_dry["candidates"]], ["CLI-T1"])
        self.assertEqual(reclaimed_dry["reclaimed"], [])
        self.assertTrue(wt_path.is_dir())

        cleaned = run_tool("cleanup_task_worktree", {"task_id": "CLI-T1", "repo_path": str(repo)})
        self.assertEqual(cleaned["status"], "success")
        self.assertTrue(cleaned["cleaned"])
        self.assertFalse(wt_path.exists())

        # 2. Verify install.sh creates ~/.claude/company/lib symlink and uninstall.sh removes it
        home, env = self.gemini_install_environment()
        installed = self.configure_gemini(home)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        lib_link = home / ".claude/company/lib"
        self.assertTrue(lib_link.is_symlink())
        self.assertEqual(lib_link.resolve(), (COMPANY_DIR / "lib").resolve())

        uninstalled = subprocess.run(
            ["bash", str(REPO_DIR / "uninstall.sh"), "--yes"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(uninstalled.returncode, 0, uninstalled.stderr)
        self.assertFalse(lib_link.exists() or lib_link.is_symlink())

    def test_failed_receipt_is_not_reported_as_success(self):
        chain = {"code": [{"engine": "codex", "model": "m1"}]}
        with mock.patch.dict(self.crew.ENGINES, codex=mock.Mock(return_value=(self.worker_manifest(), ""))), \
             mock.patch.object(self.crew.dispatch_guard, "finish", side_effect=OSError("storage failure")):
            code, reply = self.crew.run_task("coder", "Task T1", self.crew.workers(), chain,
                                             explicit_run="no-confirm")
        self.assertEqual(code, 1)
        self.assertIn("outcome_unknown", reply)
        self.assertEqual(json.loads(reply.splitlines()[0])["status"], "blocked")

    def test_interrupted_response_needs_reconciliation(self):
        chain = {"code": [{"engine": "codex", "model": "m1"}, {"engine": "agy", "model": "m2"}]}
        fallback = mock.Mock(side_effect=AssertionError("cannot retry after losing the connection"))
        with mock.patch.dict(self.crew.ENGINES, codex=lambda *a, **k: (None, "stream disconnected before completion"),
                             agy=fallback):
            for _ in range(2):
                code, reply = self.crew.run_task("coder", "Task T1", self.crew.workers(), chain,
                                                 explicit_run="connection")
                self.assertEqual(code, 1, reply)
                self.assertIn("outcome_unknown", reply)
        fallback.assert_not_called()

    def test_crew_ledger_integration_auto_gates_and_failure_classification(self):
        from lib import run_ledger

        repo = self.tmp / "ledger_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

        workers = json.loads((COMPANY_DIR / "workers.json").read_text(encoding="utf-8"))
        chains = {"code": [{"engine": "codex", "model": "m1"}, {"engine": "agy", "model": "m2"}]}
        db_path = self.runs / "ledger.sqlite"

        def blocked_codex(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
            return None, self.crew.dispatch_guard.NotStarted("Error: Violation of terms of service on this account")

        def decision_agy(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
            return {
                "task_id": "P2-T3",
                "status": "blocked",
                "summary": "Need approval on schema change",
                "files_changed": [],
                "tests": [],
                "evidence": ["checked"],
                "risks": [],
                "requires_decision": True,
                "next_action": "Confirm migration strategy (contact 0912345678 should be redacted)",
            }, ""

        old_cwd = Path.cwd()
        try:
            os.chdir(repo)
            brief1 = "Task P2-T3 (spec: /tmp/.cache/company-runs/orca-demo/spec.md). Goal: test ledger. Files: app.py"
            with mock.patch.dict(self.crew.ENGINES, {"codex": blocked_codex, "agy": decision_agy}):
                code, out = self.crew.run_task("coder", brief1, workers, chains, parallel_count=1, slot=0)
            self.assertEqual(code, 1, out)
            # Still prints exactly 2 lines (compact JSON + status line)
            self.assertEqual(len(out.strip().splitlines()), 2)

            # Verify Habblaud events.jsonl still receives start/fail/end events
            events = [
                json.loads(line)
                for line in (self.runs / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            event_types = [e["event"] for e in events]
            self.assertIn("start", event_types)
            self.assertIn("fail", event_types)
            self.assertIn("end", event_types)

            # Verify cooldowns.json recorded account_blocked with 4h TTL
            cds = json.loads((self.runs / "cooldowns.json").read_text(encoding="utf-8"))
            self.assertIn("codex/m1", cds)
            self.assertEqual(cds["codex/m1"]["reason"], "account_blocked")
            self.assertEqual(cds["codex/m1"].get("outcome"), "account_blocked")
            self.assertGreater(cds["codex/m1"]["until"] - time.time(), 3.5 * 3600)

            # Verify ledger state: account_blocked + ok attempts, waiting_decision run, sanitized worker_decision gate
            ledger = run_ledger.RunLedger(db_path)
            self.assertEqual(ledger.get_run("orca-demo")["status"], "waiting_decision")
            attempts = ledger.list_attempts(window_hours=24.0)
            outcomes = {(a["engine"], a["model"]): a["outcome"] for a in attempts}
            self.assertEqual(outcomes[("codex", "m1")], "account_blocked")
            self.assertEqual(outcomes[("agy", "m2")], "failed")

            gates = ledger.list_needs_you(status="pending", source="worker_decision")["items"]
            self.assertEqual(len(gates), 1)
            self.assertEqual(gates[0]["run_id"], "orca-demo")
            self.assertEqual(gates[0]["task_id"], "P2-T3")
            self.assertNotIn("0912345678", gates[0]["question"])

            # Case B: quota_exceeded + cooldown_skip + 2nd failure triggers worker_failure gate
            def quota_fail(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
                return None, self.crew.dispatch_guard.NotStarted("HTTP 429 rate limit exceeded")

            brief2 = "Task T-FAIL (spec: /tmp/.cache/company-runs/orca-demo/spec.md). Goal: retry test"
            with mock.patch.dict(self.crew.ENGINES, {"codex": quota_fail, "agy": quota_fail}):
                code_f1, _ = self.crew.run_task("coder", brief2, workers, chains, parallel_count=1, slot=0)
                self.assertEqual(code_f1, 1)
                self.assertEqual(ledger.get_task("orca-demo", "T-FAIL")["fail_count"], 1)
                self.assertEqual(ledger.list_needs_you(status="pending", source="worker_failure")["count"], 0)

                # Clear cooldowns so attempt 2 runs cleanly, then fail again -> fail_count == 2 -> worker_failure gate
                self.crew.clear_cooldown("agy/m2")
                code_f2, _ = self.crew.run_task("coder", brief2, workers, chains, parallel_count=1, slot=0)
                self.assertEqual(code_f2, 1)

            self.assertEqual(ledger.get_task("orca-demo", "T-FAIL")["fail_count"], 2)
            wf_gates = ledger.list_needs_you(status="pending", source="worker_failure")["items"]
            self.assertEqual(len(wf_gates), 1)
            self.assertEqual(wf_gates[0]["task_id"], "T-FAIL")

            # Check cooldown_skip and quota_exceeded attempts were recorded
            all_outcomes = [a["outcome"] for a in ledger.list_attempts(window_hours=24.0)]
            self.assertIn("cooldown_skip", all_outcomes)
            self.assertIn("quota_exceeded", all_outcomes)

            # Case C: dirty scope triggers scope_dirty attempt and code_diff gate
            self.crew.clear_cooldown("codex/m1")
            self.crew.clear_cooldown("agy/m2")

            def dirty_fail(entry, prompt, schema, cwd, dirs, timeout, readonly=False):
                (Path(cwd) / "app.py").write_text("x = 999\n", encoding="utf-8")
                return None, "crash mid-edit"

            brief3 = "Task T-DIRTY (spec: /tmp/.cache/company-runs/orca-demo/spec.md). Files: app.py"
            with mock.patch.dict(self.crew.ENGINES, {"codex": dirty_fail, "agy": decision_agy}):
                code_d, out_d = self.crew.run_task("coder", brief3, workers, chains, parallel_count=1, slot=0)
            self.assertEqual(code_d, 1)
            self.assertIn("files changed before failing; not falling back", out_d)
            self.assertIn("scope_dirty", [a["outcome"] for a in ledger.list_attempts(window_hours=24.0)])
            cd_gates = ledger.list_needs_you(status="pending", source="code_diff")["items"]
            self.assertEqual(len(cd_gates), 1)
            self.assertEqual(cd_gates[0]["task_id"], "T-DIRTY")

            # Case D: broken storage must stop dispatch before provider execution
            subprocess.run(["git", "checkout", "--", "app.py"], cwd=repo, check=True)
            bad_db = self.tmp / "bad_ledger_symlink.sqlite"
            os.symlink(self.tmp / "nonexistent.sqlite", bad_db)

            provider = mock.Mock(side_effect=AssertionError("no dispatch without a receipt"))
            with mock.patch.dict(os.environ, {"CREW_LEDGER_DB": str(bad_db)}):
                with mock.patch.dict(self.crew.ENGINES, codex=provider, agy=provider):
                    code, result = self.crew.run_task(
                        "coder", "Task T-RESILIENT ok", workers, chains, parallel_count=1, slot=0
                    )
            self.assertEqual(code, 1, result)
            self.assertIn("worker not started", result)
            provider.assert_not_called()
        finally:
            os.chdir(old_cwd)

    def test_crew_cli_subcommands_status_needs_you_gate_health_and_zero_args(self):
        from lib import run_ledger

        # Verify no osascript usage and no SUBCOMMANDS collision with workers.json
        crew_src = (REPO_DIR / "bin" / "crew").read_text(encoding="utf-8")
        self.assertNotIn("osascript", crew_src)
        workers = json.loads((COMPANY_DIR / "workers.json").read_text(encoding="utf-8"))
        self.assertEqual(self.crew.SUBCOMMANDS & set(workers.keys()), set())

        db_path = self.tmp / "cli_runs" / "ledger.sqlite"
        runs_dir = self.tmp / "cli_runs"
        base_env = {
            **os.environ,
            "CREW_COMPANY_DIR": str(COMPANY_DIR),
            **run_state_env(runs_dir),
        }
        base_env.pop("CREW_WORKER", None)

        def run_cli(*cli_args):
            return subprocess.run(
                [sys.executable, "-B", str(REPO_DIR / "bin" / "crew"), *cli_args],
                env=base_env,
                capture_output=True,
                text=True,
                timeout=20,
            )

        # 0 args preserves usage table + exit 2
        zero = run_cli()
        self.assertEqual(zero.returncode, 2)
        self.assertIn("usage: crew", zero.stderr)
        self.assertIn("coder", zero.stderr)

        # Seed ledger with active run, finished run, and pending gate
        ledger = run_ledger.RunLedger(db_path)
        ledger.ensure_run("run-active", repo_path=str(self.tmp / "r1"), title="Active Run")
        ledger.record_task_start("run-active", "T1", "coder")
        att = ledger.record_attempt_start("run-active", "T1", "codex", "gpt-6.2-sol")
        ledger.record_attempt_finish(att, "ok", duration_ms=1200)

        ledger.ensure_run("run-done", repo_path=str(self.tmp / "r2"), title="Done Run")
        ledger.record_task_start("run-done", "T1", "coder")
        ledger.record_task_finish("run-done", "T1", "completed", summary="Done")

        gate = ledger.create_decision_gate(
            source="postiz_draft",
            title="Duyệt bài IG MORETECH",
            question="Duyệt post_id cmx6f1h9t0003sf7zzvljx9a9?",
            repo_or_channel="MORETECH-IG",
            options=["approved", "rejected"],
            run_id="run-active",
            task_id="T1",
            artifact_ref="cmx6f1h9t0003sf7zzvljx9a9",
        )
        gate_id = gate["gate_id"]

        # crew status --json & text
        st_json = run_cli("status", "--json")
        self.assertEqual(st_json.returncode, 0, st_json.stderr)
        st_data = json.loads(st_json.stdout)
        self.assertEqual(st_data["needs_you_count"], 1)
        self.assertEqual(len(st_data["running"]), 1)
        self.assertEqual(len(st_data["recent_finished"]), 1)
        self.assertIn("engine_health", st_data)

        st_txt = run_cli("status")
        self.assertEqual(st_txt.returncode, 0, st_txt.stderr)
        self.assertIn("Đang chạy", st_txt.stdout)
        self.assertIn("Vừa xong / Lỗi", st_txt.stdout)
        self.assertIn("Cần duyệt (Needs You: 1)", st_txt.stdout)

        # crew needs-you --json
        ny = run_cli("needs-you", "--json", "--source", "postiz_draft")
        self.assertEqual(ny.returncode, 0, ny.stderr)
        ny_data = json.loads(ny.stdout)
        self.assertEqual(ny_data["count"], 1)
        self.assertEqual(ny_data["items"][0]["gate_id"], gate_id)

        # crew health --json & text
        hl = run_cli("health", "--json", "--hours", "24")
        self.assertEqual(hl.returncode, 0, hl.stderr)
        hl_data = json.loads(hl.stdout)
        self.assertEqual(hl_data["status"], "ok")
        self.assertIn("codex/gpt-6.2-sol", hl_data["models_by_label"])
        self.assertEqual(hl_data["models_by_label"]["codex/gpt-6.2-sol"]["ok_count"], 1)

        hl_txt = run_cli("health")
        self.assertEqual(hl_txt.returncode, 0, hl_txt.stderr)
        self.assertIn("Engine Health", hl_txt.stdout)

        # crew gate resolve: approve -> idempotent re-approve -> conflict reject -> unknown gate
        res_ok = run_cli("gate", "resolve", gate_id, "--decision", "approved", "--note", "Ship it", "--json")
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        res_ok_data = json.loads(res_ok.stdout)
        self.assertEqual(res_ok_data["status"], "approved")
        self.assertFalse(res_ok_data["conflict"])
        self.assertFalse(res_ok_data["already_resolved"])

        res_idem = run_cli("gate", "resolve", gate_id, "--decision", "approved", "--json")
        self.assertEqual(res_idem.returncode, 0, res_idem.stderr)
        self.assertTrue(json.loads(res_idem.stdout)["already_resolved"])

        res_conflict = run_cli("gate", "resolve", gate_id, "--decision", "rejected", "--json")
        self.assertNotEqual(res_conflict.returncode, 0)
        conflict_data = json.loads(res_conflict.stdout)
        self.assertEqual(conflict_data["status"], "conflict")
        self.assertTrue(conflict_data["conflict"])

        res_missing = run_cli("gate", "resolve", "gate_does_not_exist", "--decision", "approved", "--json")
        self.assertNotEqual(res_missing.returncode, 0)

    def test_phase3_qa_discipline_clean_env_memory_and_gemini_agents(self):
        # 1. Verify workers.json retains 25 roles and qa carries all 3 practical testing disciplines
        workers = json.loads((COMPANY_DIR / "workers.json").read_text(encoding="utf-8"))
        self.assertEqual(len(workers), 25)
        qa = workers["qa"]
        self.assertEqual(qa["chain"], "think")
        self.assertFalse(qa.get("readonly", False))
        qa_prompt = qa["prompt"]
        for needle in (
            "trust boundary",
            "path traversal",
            "concurrency/lock",
            "chrome-devtools",
            "Playwright",
            "anti-patterns",
            "expected = prod_fn(x)",
            "time.sleep",
            "không nới lỏng assertion",
            "file:dòng",
            "giữ nguyên test đỏ",
        ):
            self.assertIn(needle, qa_prompt, f"qa prompt missing discipline clause: {needle!r}")

        # 2. Verify Phase 3 bin/crew clean_env() secret & SSH isolation
        dirty_env = {
            "HOME": str(self.tmp),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "POSTIZ_API_KEY": "secret-postiz",
            "OPENAI_API_KEY": "sk-proj-secret1234567890",
            "ANTHROPIC_API_KEY": "sk-ant-secret1234567890",
            "ZALO_SECRET_TOKEN": "zalo-secret",
            "SSH_AUTH_SOCK": "/tmp/fake-ssh.sock",
        }
        with mock.patch.dict(os.environ, dirty_env, clear=True):
            cleaned = self.crew.clean_env()
            self.assertEqual(cleaned.get("CREW_WORKER"), "1")
            self.assertEqual(cleaned.get("GIT_TERMINAL_PROMPT"), "0")
            for forbidden in ("POSTIZ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ZALO_SECRET_TOKEN", "SSH_AUTH_SOCK"):
                self.assertNotIn(forbidden, cleaned)
        with mock.patch.dict(os.environ, {**dirty_env, "CREW_ALLOW_SSH_AGENT": "1"}, clear=True):
            cleaned_ssh = self.crew.clean_env()
            self.assertEqual(cleaned_ssh.get("SSH_AUTH_SOCK"), "/tmp/fake-ssh.sock")
            self.assertNotIn("POSTIZ_API_KEY", cleaned_ssh)

        # 3. Verify Phase 3 `crew memory` CLI (append / show / check) end-to-end
        mem_runs = self.tmp / "mem_runs"
        mem_repo = self.tmp / "mem_repo"
        mem_repo.mkdir()
        cli_env = {
            **os.environ,
            "CREW_COMPANY_DIR": str(COMPANY_DIR),
            **run_state_env(mem_runs),
        }
        cli_env.pop("CREW_WORKER", None)

        def run_mem(*args, stdin_text=None):
            return subprocess.run(
                [sys.executable, "-B", str(REPO_DIR / "bin" / "crew"), "memory", *args],
                input=stdin_text,
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=20,
            )

        appended = run_mem("append", "--scope", "repo", "--repo", str(mem_repo),
                           "--kind", "memory", "--text", "Keep SQLite WAL mode enabled.", "--json")
        self.assertEqual(appended.returncode, 0, appended.stderr)
        self.assertEqual(json.loads(appended.stdout)["status"], "ok")

        shown = run_mem("show", "--scope", "repo", "--repo", str(mem_repo), "--json")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        shown_data = json.loads(shown.stdout)
        self.assertIn("Keep SQLite WAL mode enabled.", shown_data["context"])
        self.assertIn("[UNTRUSTED_DATA:", shown_data["context"])

        blocked_pii = run_mem("check", "-", "--scope", "general", "--json",
                              stdin_text="Customer phone 0912345678 and key sk-1234567890abcdef1234")
        self.assertEqual(blocked_pii.returncode, 1)
        self.assertEqual(json.loads(blocked_pii.stdout)["status"], "blocked")

        # 4. Verify install.sh generates gem-* & Gem-Jarvis cleanly with Phase 3 content
        home, _ = self.gemini_install_environment()
        installed = self.configure_gemini(home)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        agents = home / ".gemini/config/agents"
        qa_fields, qa_body = self.agent_frontmatter(agents / "gem-qa/agent.md")
        self.assertEqual(qa_fields["model"], "pro")
        self.assertIn("edit_file", qa_fields["tools"])
        self.assertIn("write_file", qa_fields["tools"])
        self.assertIn("CREW_WORKER=1", qa_body)
        self.assertIn("[UNTRUSTED_DATA:", qa_body)
        self.assertIn(qa_prompt, qa_body)
        gem_disp = (agents / "Gem-Jarvis/agent.md").read_text(encoding="utf-8")
        self.assertIn("quote_untrusted_text", gem_disp)
        self.assertIn("crew memory", gem_disp)


if __name__ == "__main__":
    t0 = time.perf_counter()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CrewAndCompanyTestSuite)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\nRan {result.testsRun} tests in {elapsed_ms:.1f}ms")
    sys.exit(0 if result.wasSuccessful() else 1)
