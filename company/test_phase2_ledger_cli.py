"""Phase 2 integration, concurrency, security, and CLI boundary tests.

Covers:
- No `company/lib/notify.py` and no `osascript` calls in Phase 2 modules/CLI.
- Multi-process (`bin/crew` + Python workers) and multi-thread SQLite WAL concurrency,
  permissions (`0o700`/`0o600`), and symlink rejection.
- Auto Decision Gates (`worker_decision`, `worker_failure` on 2nd fail, `code_diff` on dirty scope),
  Habblaud `events.jsonl` & 2-line stdout compatibility, and PII/secret redaction.
- `create_decision_gate` PII/secret rejection vs segment alias allowlist, and
  `resolve_decision_gate` first-answer-wins semantics.
- CLI subcommands (`status`, `needs-you`, `gate resolve`, `health`) on empty DB,
  multi-repo + MORETECH data, and error exit codes.
- Strict separation of `account_blocked` vs `quota_exceeded` vs `timeout` and `ready_entry` routing.
- `publish_to_postiz(..., record_gate=False|True)` and `test_postiz_media.py` regression.

Run with either:
  python3 -B -m unittest company/test_phase2_ledger_cli.py -v
  PYTHONDONTWRITEBYTECODE=1 pytest -p no:cacheprovider -q company/test_phase2_ledger_cli.py
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
COMPANY_DIR = REPO_DIR / "company"
CREW_BIN = REPO_DIR / "bin" / "crew"

if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

import tools  # noqa: E402
from lib import engine_health, run_ledger  # noqa: E402
from test_codex_provider import write_provider_config


def _init_git_repo(repo: Path, branch: str = "main") -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "qa@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "QA Tester"], cwd=repo, check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo, check=True)
    return repo


def _install_fake_cli_shims(bin_dir: Path) -> None:
    """Create executable `codex` and `agy` shims driven by `$HOME/fake_rules.json`."""
    bin_dir.mkdir(parents=True, exist_ok=True)

    codex_script = textwrap.dedent(
        """\
        #!/usr/bin/env python3
        import fcntl
        import json
        import os
        import sys
        import time
        from pathlib import Path

        args = sys.argv[1:]
        model = ""
        out_path = ""
        cwd = os.getcwd()
        i = 0
        while i < len(args):
            if args[i] == "-m" and i + 1 < len(args):
                model = args[i + 1]
                i += 2
            elif args[i] == "-o" and i + 1 < len(args):
                out_path = args[i + 1]
                i += 2
            elif args[i] == "-C" and i + 1 < len(args):
                cwd = args[i + 1]
                i += 2
            else:
                i += 1

        prompt = sys.stdin.read()
        home = Path(os.environ["HOME"])
        rules_file = home / "fake_rules.json"
        rules = json.loads(rules_file.read_text(encoding="utf-8")) if rules_file.is_file() else []

        log_file = home / "shim_calls.jsonl"
        with open(log_file, "a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            lf.write(json.dumps({"engine": "codex", "model": model, "cwd": cwd, "args": args}) + "\\n")
            lf.flush()
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

        matched = None
        for rule in rules:
            if rule.get("engine") not in (None, "codex"):
                continue
            if rule.get("model") not in (None, model):
                continue
            substr = rule.get("prompt_contains")
            if substr and substr not in prompt:
                continue
            matched = rule
            break

        if matched is None:
            matched = {"action": "ok"}

        action = matched.get("action", "ok")
        if action == "sleep":
            time.sleep(float(matched.get("seconds", 30)))
            sys.exit(1)

        if matched.get("dirty_file"):
            target = Path(cwd) / matched["dirty_file"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(matched.get("dirty_content", "DIRTY\\n"), encoding="utf-8")

        if action == "fail":
            sys.stderr.write(matched.get("stderr", "codex failed\\n"))
            sys.exit(int(matched.get("exit_code", 1)))

        if action == "invalid_manifest":
            Path(out_path).write_text(json.dumps({"task_id": "BAD"}), encoding="utf-8")
            sys.exit(0)

        task_id = matched.get("task_id", "T-OK")
        for line in prompt.splitlines():
            if line.startswith("Task "):
                parts = line.split()
                if len(parts) >= 2:
                    task_id = parts[1].strip(".,;:")
                break

        manifest = {
            "task_id": task_id,
            "status": matched.get("status", "completed"),
            "summary": matched.get("summary", f"Completed by codex/{model}"),
            "files_changed": matched.get("files_changed", []),
            "tests": matched.get("tests", []),
            "evidence": matched.get("evidence", ["shim ok"]),
            "risks": matched.get("risks", []),
            "requires_decision": bool(matched.get("requires_decision", False)),
            "next_action": matched.get("next_action", "none"),
        }
        Path(out_path).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        sys.exit(0)
        """
    )

    agy_script = textwrap.dedent(
        """\
        #!/usr/bin/env python3
        import fcntl
        import json
        import os
        import sys
        import time
        from pathlib import Path

        args = sys.argv[1:]
        prompt = ""
        model = ""
        i = 0
        while i < len(args):
            if args[i] == "-p" and i + 1 < len(args):
                prompt = args[i + 1]
                i += 2
            elif args[i] == "--model" and i + 1 < len(args):
                model = args[i + 1]
                i += 2
            else:
                i += 1

        cwd = os.getcwd()
        home = Path(os.environ["HOME"])
        rules_file = home / "fake_rules.json"
        rules = json.loads(rules_file.read_text(encoding="utf-8")) if rules_file.is_file() else []

        log_file = home / "shim_calls.jsonl"
        with open(log_file, "a", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            lf.write(json.dumps({"engine": "agy", "model": model, "cwd": cwd, "args": args}) + "\\n")
            lf.flush()
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

        matched = None
        for rule in rules:
            if rule.get("engine") not in (None, "agy"):
                continue
            if rule.get("model") not in (None, model):
                continue
            substr = rule.get("prompt_contains")
            if substr and substr not in prompt:
                continue
            matched = rule
            break

        if matched is None:
            matched = {"action": "ok"}

        action = matched.get("action", "ok")
        if action == "sleep":
            time.sleep(float(matched.get("seconds", 30)))
            sys.exit(1)

        if matched.get("dirty_file"):
            target = Path(cwd) / matched["dirty_file"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(matched.get("dirty_content", "DIRTY\\n"), encoding="utf-8")

        if action == "fail":
            if matched.get("stdout_error_json"):
                print(json.dumps({"status": "ERROR", "error": matched.get("stderr", "agy error")}, ensure_ascii=False))
                sys.exit(0)
            sys.stderr.write(matched.get("stderr", "agy failed\\n"))
            sys.exit(int(matched.get("exit_code", 1)))

        if action == "invalid_manifest":
            print(json.dumps({"status": "OK", "structured_output": {"task_id": "BAD"}}))
            sys.exit(0)

        task_id = matched.get("task_id", "T-OK")
        for line in prompt.splitlines():
            if line.startswith("Task "):
                parts = line.split()
                if len(parts) >= 2:
                    task_id = parts[1].strip(".,;:")
                break

        manifest = {
            "task_id": task_id,
            "status": matched.get("status", "completed"),
            **({"tasks": []} if model == "planner-agy" else {}),
            "summary": matched.get("summary", f"Completed by agy/{model}"),
            "files_changed": matched.get("files_changed", []),
            "tests": matched.get("tests", []),
            "evidence": matched.get("evidence", ["shim ok"]),
            "risks": matched.get("risks", []),
            "requires_decision": bool(matched.get("requires_decision", False)),
            "next_action": matched.get("next_action", "none"),
        }
        print(json.dumps({"status": "OK", "structured_output": manifest}, ensure_ascii=False))
        sys.exit(0)
        """
    )

    for name, content in (("codex", codex_script), ("agy", agy_script)):
        path = bin_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)


class _FakeHTTPResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class Phase2LedgerCliTestSuite(unittest.TestCase):
    def test_review_round_limit_cli_and_resolution(self) -> None:
        repo = _init_git_repo(self.tmp / "review_repo")
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        for task in ("R1", "R2", "R3"):
            result = self._run_crew("--run", "review-run", "qa", f"Task {task} review", cwd=repo)
            self.assertEqual(result.returncode, 1, result.stderr)
        calls = (self.fake_home / "shim_calls.jsonl").read_text().splitlines()
        blocked = self._run_crew("--run", "review-run", "qa", "Task R4 review", cwd=repo)
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertEqual(len((self.fake_home / "shim_calls.jsonl").read_text().splitlines()), len(calls))
        ledger = run_ledger.RunLedger(self.db_path)
        gates = ledger.list_needs_you(status="pending", source="worker_failure")["items"]
        gate = next(g for g in gates if g["title"] == "Giới hạn vòng soát: qa")
        self.assertIn(f"crew gate resolve {gate['gate_id']} approved", blocked.stdout)
        again = self._run_crew("--run", "review-run", "qa", "Task R5 review", cwd=repo)
        self.assertEqual(again.returncode, 2)
        gates = ledger.list_needs_you(status="pending", source="worker_failure")["items"]
        self.assertEqual(sum(g["title"] == gate["title"] for g in gates), 1)
        self.assertEqual(self._run_crew("gate", "resolve", gate["gate_id"], "rejected").returncode, 0)
        self.assertEqual(self._run_crew("--run", "review-run", "qa", "Task R6 review", cwd=repo).returncode, 2)
        gate = next(g for g in ledger.list_needs_you(status="pending", source="worker_failure")["items"]
                    if g["title"] == "Giới hạn vòng soát: qa")
        self.assertEqual(self._run_crew("gate", "resolve", gate["gate_id"], "approved").returncode, 0)
        self.assertEqual(self._run_crew("--run", "review-run", "qa", "Task R7 review", cwd=repo).returncode, 1)

    def test_review_parallel_counts_once_and_does_not_block_other_roles(self) -> None:
        repo = _init_git_repo(self.tmp / "parallel_review_repo")
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        parallel = self._run_crew("--run", "parallel-run", "qa", "Task P1 review",
                                  "qa", "Task P2 review", cwd=repo)
        self.assertEqual(parallel.returncode, 1, parallel.stderr)
        ledger = run_ledger.RunLedger(self.db_path)
        self.assertEqual(ledger.review_round_limit("parallel-run", "qa", "P3", True)["rounds"], 1)
        for task in ("P3", "P4"):
            self.assertEqual(self._run_crew("--run", "parallel-run", "qa", f"Task {task} review",
                                            cwd=repo).returncode, 1)
        mixed = self._run_crew("--run", "parallel-run", "qa", "Task P5 review",
                               "coder", "Task C1 work", cwd=repo)
        self.assertEqual(mixed.returncode, 2)
        self.assertEqual(ledger.get_task("parallel-run", "C1")["role"], "coder")

    def test_review_round_scopes_and_resets(self) -> None:
        ledger = run_ledger.RunLedger(self.db_path)

        def attempt(run: str, task: str, pid: int, outcome: str = "ok") -> None:
            ledger.record_task_start(run, task, "qa")
            aid = ledger.record_attempt_start(run, task, "codex", "model", pid=pid)
            ledger.record_attempt_finish(aid, outcome)

        for pid in (1, 2, 3):
            attempt("ops", "DOC1", pid)
        attempt("ops", "DOC1", 3)
        attempt("ops", "DOC1", 4, "failed")
        self.assertEqual(ledger.review_round_limit("ops", "qa", "DOC1", False)["rounds"], 3)
        self.assertEqual(ledger.review_round_limit("ops", "qa", "DOC2", False)["rounds"], 0)
        ledger.record_task_finish("ops", "DOC1", "completed")
        self.assertEqual(ledger.review_round_limit("ops", "qa", "DOC1", False)["rounds"], 0)
        for pid in (10, 11, 12):
            attempt("repo:old", f"T{pid}", pid)
        conn = ledger._open_connection()
        try:
            conn.execute("UPDATE attempts SET finished_at = finished_at - 90000 WHERE run_id = ?", ("repo:old",))
        finally:
            conn.close()
        self.assertEqual(ledger.review_round_limit("repo:old", "qa", "T13", True)["rounds"], 0)
        attempt("ops", "DOC1", 5)
        self.assertEqual(ledger.review_round_limit("ops", "qa", "DOC1", False)["rounds"], 1)

    def _run_concurrent_crew(
        self,
        invocations: list[tuple[list[str], Path]],
        extra_env: dict[str, str] | None = None,
    ) -> list[tuple[int, str, str]]:
        """Launch multiple `bin/crew` OS processes simultaneously via pipe barrier (no sleep)."""
        starter = textwrap.dedent(
            """\
            import os, sys
            ready_fd = int(sys.argv[1])
            go_fd = int(sys.argv[2])
            os.write(ready_fd, b"1")
            os.close(ready_fd)
            os.read(go_fd, 1)
            os.close(go_fd)
            os.execv(sys.executable, [sys.executable, "-B", *sys.argv[3:]])
            """
        )
        go_r, go_w = os.pipe()
        ready_pipes: list[tuple[int, int]] = []
        procs: list[subprocess.Popen[str]] = []
        env = self._base_env(extra=extra_env)
        try:
            for args, cwd in invocations:
                r_fd, w_fd = os.pipe()
                ready_pipes.append((r_fd, w_fd))
                proc = subprocess.Popen(
                    [sys.executable, "-B", "-c", starter, str(w_fd), str(go_r), str(CREW_BIN), *args],
                    cwd=str(cwd),
                    env=env,
                    pass_fds=(w_fd, go_r),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                os.close(w_fd)
                procs.append(proc)
            os.close(go_r)
            go_r = -1
            for r_fd, _ in ready_pipes:
                self.assertEqual(os.read(r_fd, 1), b"1")
                os.close(r_fd)
            ready_pipes.clear()
            os.close(go_w)
            go_w = -1
            results: list[tuple[int, str, str]] = []
            for proc in procs:
                stdout, stderr = proc.communicate(timeout=30)
                results.append((proc.returncode, stdout, stderr))
            return results
        finally:
            for fd in (go_r, go_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            for r_fd, _ in ready_pipes:
                try:
                    os.close(r_fd)
                except OSError:
                    pass
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_review_round_limit_concurrent_crew_processes(self) -> None:
        repo = _init_git_repo(self.tmp / "conc_review_repo")
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        for task in ("R1", "R2", "R3"):
            res = self._run_crew("--run", "conc-limit", "qa", f"Task {task} review", cwd=repo)
            self.assertEqual(res.returncode, 1, res.stderr)
        calls_before = len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines())

        # Race two OS `bin/crew` processes at round 4: both must block on the exact same single gate.
        pair_blocked = self._run_concurrent_crew(
            [
                (["--run", "conc-limit", "qa", "Task R4A review"], repo),
                (["--run", "conc-limit", "qa", "Task R4B review"], repo),
            ]
        )
        gate_ids: list[str] = []
        for rc, stdout, stderr in pair_blocked:
            self.assertEqual(rc, 2, stderr)
            lines = [ln for ln in stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, stdout)
            match = re.search(r"gate (gate_[a-f0-9]+); mở tiếp: crew gate resolve (gate_[a-f0-9]+) approved", lines[0])
            self.assertIsNotNone(match, lines[0])
            self.assertEqual(match.group(1), match.group(2))
            gate_ids.append(match.group(1))
        self.assertEqual(gate_ids[0], gate_ids[1])
        self.assertEqual(
            len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines()),
            calls_before,
        )
        ledger = run_ledger.RunLedger(self.db_path)
        pending = [
            g for g in ledger.list_needs_you(status="pending", source="worker_failure")["items"]
            if g["run_id"] == "conc-limit" and g["title"] == "Giới hạn vòng soát: qa"
        ]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["gate_id"], gate_ids[0])

        # Two concurrent OS `bin/crew` processes (distinct PIDs) at round 0 count as 2 rounds.
        pair_ok = self._run_concurrent_crew(
            [
                (["--run", "conc-two", "qa", "Task C1 review"], repo),
                (["--run", "conc-two", "qa", "Task C2 review"], repo),
            ]
        )
        for rc, _, stderr in pair_ok:
            self.assertEqual(rc, 1, stderr)
            self.assertNotIn("database is locked", stderr.lower())
            self.assertNotIn("ledger warning", stderr.lower())
        self.assertEqual(ledger.review_round_limit("conc-two", "qa", "C3", True)["rounds"], 2)

    def test_review_round_limit_completed_then_rerun_and_non_eng_cli(self) -> None:
        repo = _init_git_repo(self.tmp / "rerun_ops_repo")
        # Non-engineering readonly role (`business_reviewer`, dept=operations): counts by (run_id, role, task_id).
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        for _ in range(2):
            res = self._run_crew("--run", "ops-rerun", "business_reviewer", "Task DOC1 review", cwd=repo)
            self.assertEqual(res.returncode, 1, res.stderr)
        # Round 3 completes DOC1 -> resets counter and persists pass marker on attempt.
        self._set_shim_rules([{"action": "ok", "status": "completed"}])
        res3 = self._run_crew("--run", "ops-rerun", "business_reviewer", "Task DOC1 review", cwd=repo)
        self.assertEqual(res3.returncode, 0, res3.stderr)

        # Re-running the completed DOC1 clears tasks.completed_at; failing again must start counting from 1, not 4.
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        for expected_rounds in (1, 2, 3):
            res = self._run_crew("--run", "ops-rerun", "business_reviewer", "Task DOC1 review", cwd=repo)
            self.assertEqual(res.returncode, 1, res.stderr)
            ledger = run_ledger.RunLedger(self.db_path)
            if expected_rounds < 3:
                self.assertEqual(
                    ledger.review_round_limit("ops-rerun", "business_reviewer", "DOC1", False)["rounds"],
                    expected_rounds,
                )

        calls_before = len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines())
        blocked = self._run_crew("--run", "ops-rerun", "business_reviewer", "Task DOC1 review", cwd=repo)
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertEqual(
            len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines()),
            calls_before,
        )
        # Another document (DOC2) in the same operations run must not be blocked.
        doc2 = self._run_crew("--run", "ops-rerun", "business_reviewer", "Task DOC2 review", cwd=repo)
        self.assertEqual(doc2.returncode, 1, doc2.stderr)

        # Resolving the gate as `resolved` (not only `approved`) must also reset the counter.
        ledger = run_ledger.RunLedger(self.db_path)
        gate = next(
            g for g in ledger.list_needs_you(status="pending", source="worker_failure")["items"]
            if g["title"] == "Giới hạn vòng soát: business_reviewer/DOC1"
        )
        self.assertEqual(self._run_crew("gate", "resolve", gate["gate_id"], "resolved").returncode, 0)
        unblocked = self._run_crew("--run", "ops-rerun", "business_reviewer", "Task DOC1 review", cwd=repo)
        self.assertEqual(unblocked.returncode, 1, unblocked.stderr)

        # Engine failures on readonly role (`security_reviewer`) must never count as review rounds.
        self._set_custom_chains({"review": [{"engine": "codex", "model": "rev-m"}]})
        self._set_shim_rules([{"action": "fail", "stderr": "HTTP 429 usage limit\n"}])
        for idx in range(3):
            fail_res = self._run_crew("--run", "eng-err", "security_reviewer", f"Task S{idx} audit", cwd=repo)
            self.assertEqual(fail_res.returncode, 1)
        self._set_shim_rules([{"action": "ok", "status": "completed"}])
        ok_res = self._run_crew("--run", "eng-err", "security_reviewer", "Task S3 audit", cwd=repo)
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)

    def test_review_round_limit_repo_24h_window_cli(self) -> None:
        repo = _init_git_repo(self.tmp / "repo_24h")
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        # Inferred `repo:...` run (no --run, no CREW_RUN_ID, no spec slug)
        for task in ("W1", "W2", "W3"):
            res = self._run_crew("qa", f"Task {task} check", cwd=repo)
            self.assertEqual(res.returncode, 1, res.stderr)
        blocked_fresh = self._run_crew("qa", "Task W4 check", cwd=repo)
        self.assertEqual(blocked_fresh.returncode, 2, blocked_fresh.stderr)

        ledger = run_ledger.RunLedger(self.db_path)
        repo_runs = [r["run_id"] for r in ledger.list_runs_status(include_completed=True)["runs"] if r["run_id"].startswith("repo:")]
        self.assertEqual(len(repo_runs), 1)
        conn = ledger._open_connection()
        try:
            conn.execute("UPDATE attempts SET finished_at = finished_at - 90000 WHERE run_id = ?", (repo_runs[0],))
        finally:
            conn.close()
        # After 24h, `repo:` rounds expire so CLI allows QA again.
        allowed_after_24h = self._run_crew("qa", "Task W5 check", cwd=repo)
        self.assertEqual(allowed_after_24h.returncode, 1, allowed_after_24h.stderr)

        # Explicit non-`repo:` run does NOT expire after 24h.
        for task in ("E1", "E2", "E3"):
            self.assertEqual(self._run_crew("--run", "explicit-24h", "qa", f"Task {task} check", cwd=repo).returncode, 1)
        conn = ledger._open_connection()
        try:
            conn.execute("UPDATE attempts SET finished_at = finished_at - 90000 WHERE run_id = ?", ("explicit-24h",))
        finally:
            conn.close()
        still_blocked = self._run_crew("--run", "explicit-24h", "qa", "Task E4 check", cwd=repo)
        self.assertEqual(still_blocked.returncode, 2, still_blocked.stderr)

    def test_no_dispatch_if_ledger_cannot_reserve(self) -> None:
        repo = _init_git_repo(self.tmp / "bad_ledger_repo")
        self._set_shim_rules([{"action": "ok", "status": "completed"}])

        corrupt_db = self.tmp / "corrupt.sqlite"
        corrupt_db.write_bytes(b"not a valid sqlite file")

        broken_schema_db = self.tmp / "broken_schema.sqlite"
        run_ledger.RunLedger(broken_schema_db)
        conn = sqlite3.connect(str(broken_schema_db))
        try:
            conn.execute("DROP TABLE decision_gates")
            conn.commit()
        finally:
            conn.close()

        sentinel = self.tmp / "qa_symlink_target.sqlite"
        sentinel.write_bytes(b"KEEP")
        sym_db = self.tmp / "qa_sym.sqlite"
        sym_db.symlink_to(sentinel)

        for label, bad_db in (("corrupt", corrupt_db), ("broken_schema", broken_schema_db), ("symlink", sym_db)):
            with self.subTest(case=label):
                res = self._run_crew(
                    "--run", f"bad-{label}", "qa", f"Task B-{label} review",
                    cwd=repo,
                    extra_env={"CREW_LEDGER_DB": str(bad_db)},
                )
                if label == "broken_schema" and res.returncode == 0:
                    # The ledger may repair a missing table at startup. Require a durable receipt.
                    with sqlite3.connect(str(bad_db)) as check:
                        self.assertEqual(check.execute("SELECT state FROM dispatch_receipts").fetchone()[0], "confirmed")
                else:
                    self.assertNotEqual(res.returncode, 0, res.stderr)
                    self.assertNotIn("manifest=ok", res.stdout)
                    self.assertIn("ledger warning", res.stderr)
        self.assertEqual(sentinel.read_bytes(), b"KEEP")

    def test_review_round_limit_failed_attempt_cannot_spoof_completed_mark(self) -> None:
        repo = _init_git_repo(self.tmp / "spoof_mark_repo")
        self._set_custom_chains({"think": [{"engine": "codex", "model": "qa-m"}]})
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        for task in ("S1", "S2"):
            self.assertEqual(self._run_crew("--run", "spoof-run", "qa", f"Task {task} review", cwd=repo).returncode, 1)
        # Engine failure whose stderr happens to equal the internal `_PASSED_MARK` must NOT reset rounds.
        self._set_shim_rules([{"action": "fail", "stderr": "task_completed\n"}])
        self.assertEqual(self._run_crew("--run", "spoof-run", "qa", "Task S3E review", cwd=repo).returncode, 1)
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        self.assertEqual(self._run_crew("--run", "spoof-run", "qa", "Task S4 review", cwd=repo).returncode, 1)
        calls_before = len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines())
        blocked = self._run_crew("--run", "spoof-run", "qa", "Task S5 review", cwd=repo)
        self.assertEqual(blocked.returncode, 2, f"Engine failure stderr reset review rounds: {blocked.stdout}\n{blocked.stderr}")
        self.assertEqual(
            len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines()),
            calls_before,
        )

    def test_review_round_limit_pii_task_id_and_repo_path_cli(self) -> None:
        repo = _init_git_repo(self.tmp / "client_0912345678_repo")
        self._set_shim_rules([{"action": "ok", "status": "partial"}])
        for _ in range(3):
            res = self._run_crew(
                "--run", "ops-pii-cli", "business_reviewer", "Task 0987654321 review", cwd=repo
            )
            self.assertEqual(res.returncode, 1, res.stderr)

        calls_before = len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines())
        blocked = self._run_crew(
            "--run", "ops-pii-cli", "business_reviewer", "Task 0987654321 review", cwd=repo
        )
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertEqual(
            len((self.fake_home / "shim_calls.jsonl").read_text(encoding="utf-8").splitlines()),
            calls_before,
        )
        # Another task in the same run (even with a phone number) must still count independently.
        other = self._run_crew(
            "--run", "ops-pii-cli", "business_reviewer", "Task 0911223344 review", cwd=repo
        )
        self.assertEqual(other.returncode, 1, other.stderr)
        self.assertEqual(len((self.fake_home / "shim_calls.jsonl").read_text().splitlines()), calls_before + 1)

        ledger = run_ledger.RunLedger(self.db_path)
        task_row = ledger.get_task("ops-pii-cli", "0987654321")
        self.assertIsNotNone(task_row)
        gates = [
            g for g in ledger.list_needs_you(status="pending", source="worker_failure")["items"]
            if g["run_id"] == "ops-pii-cli"
        ]
        self.assertEqual(len(gates), 1)
        gate = gates[0]
        self.assertEqual(gate["task_id"], task_row["task_id"])
        self.assertNotIn("0987654321", gate["title"])
        self.assertIn("[REDACTED:vn_phone]", gate["title"])
        self.assertNotIn("0912345678", gate["repo_or_channel"])
        self.assertIn("[REDACTED:vn_phone]", gate["repo_or_channel"])

        self.assertEqual(self._run_crew("gate", "resolve", gate["gate_id"], "approved").returncode, 0)
        reopened = self._run_crew(
            "--run", "ops-pii-cli", "business_reviewer", "Task 0987654321 review", cwd=repo
        )
        self.assertEqual(reopened.returncode, 1, reopened.stderr)

    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.runs_dir / "ledger.sqlite"
        self.run_state_env = {
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.db_path),
            "CREW_TRUSTED_HOOKS_PATH": str(self.runs_dir / "trusted_hooks.json"),
            "CREW_QUOTA_LIMIT": "0",
        }
        self.enterContext(mock.patch.dict(os.environ, self.run_state_env))
        os.environ.pop("CREW_WORKER", None)
        self.company_dir = self.tmp / "company"
        self.company_dir.mkdir(parents=True, exist_ok=True)
        for name in ("workers.json", "chains.json", "contract.md", "tools.py", "schemas", "lib"):
            src = COMPANY_DIR / name
            (self.company_dir / name).symlink_to(src, target_is_directory=src.is_dir())

        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        write_provider_config(self.fake_home / ".codex")
        self.fake_bin = self.tmp / "bin"
        _install_fake_cli_shims(self.fake_bin)

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def _base_env(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("CREW_WORKER", None)
        env.pop("CREW_RUN_ID", None)
        env.pop("CREW_TIMEOUT", None)
        env.pop("CREW_COOLDOWN", None)
        env.pop("CREW_BLOCKED_COOLDOWN", None)
        env["HOME"] = str(self.fake_home)
        env.pop("CODEX_HOME", None)
        env["PATH"] = f"{self.fake_bin}{os.pathsep}{env.get('PATH', '')}"
        env["CREW_COMPANY_DIR"] = str(self.company_dir)
        env.update(self.run_state_env)
        if extra:
            env.update(extra)
        return env

    def _set_shim_rules(self, rules: list[dict[str, object]]) -> None:
        (self.fake_home / "fake_rules.json").write_text(
            json.dumps(rules, ensure_ascii=False),
            encoding="utf-8",
        )

    def _set_custom_chains(
        self,
        chains_data: dict[str, object],
        local_data: dict[str, object] | None = None,
    ) -> None:
        chains_link = self.company_dir / "chains.json"
        if chains_link.is_symlink() or chains_link.exists():
            chains_link.unlink()
        chains_link.write_text(json.dumps(chains_data, ensure_ascii=False), encoding="utf-8")
        local_path = self.company_dir / "chains.local.json"
        if local_data is None:
            if local_path.exists() or local_path.is_symlink():
                local_path.unlink()
        else:
            local_path.write_text(json.dumps(local_data, ensure_ascii=False), encoding="utf-8")

    def _run_crew(
        self,
        *args: str,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(CREW_BIN), *args],
            cwd=str(cwd or self.tmp),
            env=self._base_env(extra=extra_env),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _run_tools_cli(
        self,
        tool_name: str,
        payload: dict[str, object],
        *,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(COMPANY_DIR / "tools.py"),
                tool_name,
                json.dumps(payload, ensure_ascii=False),
            ],
            cwd=str(REPO_DIR),
            env=self._base_env(extra=extra_env),
            capture_output=True,
            text=True,
            timeout=20,
        )

    # --- 1. Decision: No macOS osascript / notify.py ---

    def test_01_no_notify_module_and_no_osascript_in_phase2(self) -> None:
        self.assertFalse(
            (COMPANY_DIR / "lib" / "notify.py").exists(),
            "company/lib/notify.py must NOT exist",
        )
        for rel_path in (
            COMPANY_DIR / "lib" / "run_ledger.py",
            COMPANY_DIR / "lib" / "engine_health.py",
            CREW_BIN,
            COMPANY_DIR / "tools.py",
            COMPANY_DIR / "mcp_server.py",
        ):
            src = rel_path.read_text(encoding="utf-8")
            self.assertNotIn("osascript", src, f"osascript found in {rel_path}")

        self.assertNotIn("notify", inspect.signature(run_ledger.create_decision_gate).parameters)
        self.assertNotIn("notify", inspect.signature(run_ledger.RunLedger.create_decision_gate).parameters)
        self.assertNotIn("notify", inspect.signature(tools.create_decision_gate).parameters)

    def test_planner_cli_passes_only_the_scoped_run_directory_to_both_engines(self) -> None:
        repo = _init_git_repo(self.tmp / "planner-repo")
        self._set_custom_chains({"think": [
            {"engine": "codex", "model": "planner-codex"},
            {"engine": "agy", "model": "planner-agy"},
        ]})
        self._set_shim_rules([{"engine": "codex", "action": "fail", "stderr": "engine stopped"}])
        (self.runs_dir / "linked").symlink_to(self.runs_dir / "actual-plan", target_is_directory=True)
        calls_log = self.fake_home / "shim_calls.jsonl"
        for slug, expected in (("actual-plan", [str(self.runs_dir / "actual-plan")]), ("linked", [])):
            with self.subTest(slug=slug):
                proc = self._run_crew(
                    "--engine", "codex", "architect", f"Spec ghi vào {self.runs_dir}/{slug}/spec.md", cwd=repo,
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("outcome_unknown", proc.stdout)
                proc = self._run_crew("--engine", "agy", "architect",
                                      f"Task Independent. Spec ghi vào {self.runs_dir}/{slug}/spec.md", cwd=repo)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(proc.stdout.splitlines()), 2, proc.stdout)
                calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
                self.assertEqual([call["engine"] for call in calls], ["codex", "agy"])
                for call in calls:
                    args = call["args"]
                    self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--add-dir"], expected)
                calls_log.unlink()

    def test_crew_cli_records_cooldowns_only_for_errors_in_stderr_tail(self) -> None:
        repo = _init_git_repo(self.tmp / "stderr-repo")
        self._set_custom_chains({"code": [{"engine": "codex", "model": "stderr-test"}]})
        earlier_output = "account suspended\nHTTP 429\n" + "normal output\n" * 20
        ledger = run_ledger.RunLedger(self.db_path)
        for task_id, ending, outcome in (("T1", "SyntaxError", "failed"), ("T2", "HTTP 429", "quota_exceeded")):
            with self.subTest(task_id=task_id):
                self._set_shim_rules([{"action": "fail", "stderr": earlier_output + ending + "\n"}])
                proc = self._run_crew("coder", f"Task {task_id}", cwd=repo, extra_env={"CREW_RUN_ID": "stderr"})
                self.assertEqual(proc.returncode, 1, proc.stderr)
                attempts = [a for a in ledger.list_attempts() if a["task_id"] == task_id]
                self.assertEqual([a["outcome"] for a in attempts], [outcome])
                state = self.runs_dir / "cooldowns.json"
                entries = json.loads(state.read_text()) if state.exists() else {}
                self.assertEqual("codex/stderr-test" in entries, outcome == "quota_exceeded", entries)

    def test_crew_cli_refuses_workspaces_containing_protected_run_state(self) -> None:
        workspace = self.tmp / "workspace"
        state = workspace / "state"
        state.mkdir(parents=True)
        alias = self.tmp / "state-alias"
        alias.symlink_to(state, target_is_directory=True)
        self._set_shim_rules([{"action": "ok", "task_id": "T-SAFE"}])

        for role, cwd, path_env, path, label in (
            ("coder", self.runs_dir, "CREW_RUNS_DIR", self.runs_dir, "RUNS"),
            ("architect", workspace, "CREW_RUNS_DIR", alias / "runs", "RUNS"),
            ("security_reviewer", workspace, "CREW_LEDGER_DB", alias / "custom.sqlite", "ledger"),
            ("coder", state, "CREW_TRUSTED_HOOKS_PATH", alias / "custom.json", "trust store"),
        ):
            with self.subTest(role=role, cwd=cwd, path_env=path_env):
                proc = self._run_crew(role, "Task T-SAFE", cwd=cwd, extra_env={path_env: str(path)})
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("refusing", proc.stderr)
                self.assertIn(label, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertFalse((self.fake_home / "shim_calls.jsonl").exists())
        self.assertFalse((state / "runs").exists())

    # --- 2. Multi-process & Multi-thread SQLite WAL Concurrency + Permissions ---

    def test_02_multiprocess_bin_crew_and_multithread_wal_concurrency(self) -> None:
        repo_a = _init_git_repo(self.tmp / "repo-alpha")
        repo_b = _init_git_repo(self.tmp / "repo-beta")
        self._set_shim_rules([{"action": "ok"}])

        # Launch 6 concurrent `bin/crew` OS processes (10 total tasks across 2 repos)
        specs = [
            (repo_a, ["coder", "Task P2-C1 build api", "security_reviewer", "Task P2-R1 review api"]),
            (repo_a, ["qa", "Task P2-Q1 test api"]),
            (repo_a, ["coder", "Task P2-C2 add endpoint", "qa", "Task P2-Q2 verify endpoint"]),
            (repo_b, ["coder", "Task P2-B1 build ui", "security_reviewer", "Task P2-B2 review ui"]),
            (repo_b, ["debugger", "Task P2-B3 trace bug"]),
            (repo_b, ["docs_writer", "Task P2-B4 update docs", "qa", "Task P2-B5 check docs"]),
        ]
        procs: list[tuple[subprocess.Popen[str], list[str]]] = []
        for idx, (cwd, cli_args) in enumerate(specs):
            proc = subprocess.Popen(
                [sys.executable, "-B", str(CREW_BIN), *cli_args],
                cwd=str(cwd),
                env=self._base_env(extra={"CREW_RUN_ID": f"conc-run-{idx % 2}"}),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append((proc, cli_args))

        outputs: list[tuple[list[str], int, str, str]] = []
        try:
            for proc, cli_args in procs:
                stdout, stderr = proc.communicate(timeout=45)
                outputs.append((cli_args, proc.returncode, stdout, stderr))
        finally:
            for proc, _ in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

        for cli_args, rc, stdout, stderr in outputs:
            self.assertEqual(rc, 0, f"crew failed for {cli_args}: {stdout}\n{stderr}")
            self.assertNotIn("database is locked", stderr.lower())
            self.assertNotIn("ledger warning", stderr.lower())
            expected_pairs = len(cli_args) // 2
            out_lines = [ln for ln in stdout.splitlines() if ln.strip()]
            self.assertEqual(len(out_lines), expected_pairs * 2, f"Expected 2 lines/task: {stdout}")

        # Verify DB & parent directory permissions, WAL mode, PRAGMAs
        self.assertTrue(self.db_path.is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(self.db_path.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(self.db_path).st_mode), 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                self.assertEqual(stat.S_IMODE(os.lstat(sidecar).st_mode), 0o600)

        ledger = run_ledger.RunLedger(self.db_path)
        conn = ledger._open_connection()
        try:
            self.assertEqual(str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower(), "wal")
            self.assertEqual(int(conn.execute("PRAGMA user_version;").fetchone()[0]), 1)
            self.assertEqual(int(conn.execute("PRAGMA foreign_keys;").fetchone()[0]), 1)
        finally:
            conn.close()

        attempts = ledger.list_attempts(window_hours=24.0)
        self.assertEqual(len(attempts), 10)
        self.assertTrue(all(a["outcome"] == "ok" for a in attempts))

        # Verify Habblaud events.jsonl contains valid, non-interleaved JSON for all 10 tasks
        events_file = self.runs_dir / "events.jsonl"
        events = [json.loads(ln) for ln in events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(sum(1 for e in events if e.get("event") == "start"), 10)
        self.assertEqual(sum(1 for e in events if e.get("event") == "end"), 10)

        # Mixed multi-process + multi-thread stress on a brand-new DB + cross-process gate race
        stress_db = self.runs_dir / "stress.sqlite"
        seed_ledger = run_ledger.RunLedger(stress_db)
        race_gate = seed_ledger.create_decision_gate(
            source="worker_decision",
            title="Multi-process race",
            question="Approve concurrent run?",
            repo_or_channel="agent-company",
        )
        race_gate_id = race_gate["gate_id"]

        worker_code = textwrap.dedent(
            f"""\
            import json, os, sys, threading
            sys.path.insert(0, {str(COMPANY_DIR)!r})
            from lib import run_ledger

            proc_idx = int(sys.argv[1])
            db_path = sys.argv[2]
            gate_id = sys.argv[3]
            n_threads = 4
            barrier = threading.Barrier(n_threads)
            errors = []
            gate_results = []
            lock = threading.Lock()

            def run_thread(t_idx):
                try:
                    barrier.wait(timeout=10.0)
                    lg = run_ledger.RunLedger(db_path)
                    rid = f"mp-run-{{proc_idx}}-{{t_idx}}"
                    lg.ensure_run(rid, title=f"MP {{proc_idx}}-{{t_idx}}")
                    lg.record_task_start(rid, "T1", "coder")
                    att = lg.record_attempt_start(rid, "T1", "codex", "gpt-6.2-sol")
                    lg.record_attempt_finish(att, "ok", duration_ms=10 + t_idx)
                    lg.record_task_finish(rid, "T1", "completed", summary="done")
                    lg.list_runs_status()
                    dec = "approved" if (proc_idx + t_idx) % 2 == 0 else "rejected"
                    res = lg.resolve_decision_gate(
                        gate_id, dec, resolution=f"proc {{proc_idx}} thr {{t_idx}}", resolved_by=f"u-{{proc_idx}}-{{t_idx}}"
                    )
                    with lock:
                        gate_results.append(res)
                except BaseException as exc:
                    with lock:
                        errors.append(repr(exc))

            threads = [threading.Thread(target=run_thread, args=(t,)) for t in range(n_threads)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=30.0)
            print(json.dumps({{"errors": errors, "gate_results": gate_results}}))
            sys.exit(0 if not errors else 1)
            """
        )

        mp_procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", worker_code, str(p), str(stress_db), race_gate_id],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for p in range(4)
        ]
        all_gate_results: list[dict[str, object]] = []
        mp_outputs: list[tuple[int, int, str, str]] = []
        try:
            for p_idx, proc in enumerate(mp_procs):
                out, err = proc.communicate(timeout=45)
                mp_outputs.append((p_idx, proc.returncode, out, err))
        finally:
            for proc in mp_procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

        for p_idx, rc, out, err in mp_outputs:
            self.assertEqual(rc, 0, f"Stress child {p_idx} failed: {out}\n{err}")
            payload = json.loads(out)
            self.assertEqual(payload["errors"], [])
            all_gate_results.extend(payload["gate_results"])

        self.assertEqual(len(all_gate_results), 16)
        winners = [r for r in all_gate_results if not r.get("already_resolved") and not r.get("conflict")]
        conflicts = [r for r in all_gate_results if r.get("conflict")]
        idemp = [r for r in all_gate_results if r.get("already_resolved") and not r.get("conflict")]
        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner, got {winners!r}")
        self.assertEqual(len(idemp), 7)
        self.assertEqual(len(conflicts), 8)

        stress_ledger = run_ledger.RunLedger(stress_db)
        self.assertEqual(len(stress_ledger.list_runs_status(include_completed=True, limit=50)["runs"]), 16)
        self.assertEqual(len(stress_ledger.list_attempts(window_hours=24.0)), 16)
        final_gate = stress_ledger.get_gate(race_gate_id)
        self.assertEqual(final_gate["status"], winners[0]["status"])
        self.assertEqual(final_gate["resolution"], winners[0]["resolution"])

    # --- 3. Permission Hardening & Symlink Rejection ---

    def test_03_permissions_hardening_and_symlink_rejection(self) -> None:
        # Loose existing directory (0o755) & file (0o644) must be tightened to 0o700 / 0o600
        loose_dir = self.tmp / "loose_runs"
        loose_dir.mkdir(mode=0o755)
        os.chmod(loose_dir, 0o755)
        loose_db = loose_dir / "ledger.sqlite"
        loose_db.write_bytes(b"")
        os.chmod(loose_db, 0o644)

        run_ledger.RunLedger(loose_db)
        self.assertEqual(stat.S_IMODE(os.lstat(loose_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(loose_db).st_mode), 0o600)

        # Symlink attacks must all be rejected without touching targets
        target_sentinel = self.tmp / "target_sentinel.sqlite"
        target_sentinel.write_bytes(b"UNTOUCHED")
        dangling_db = self.tmp / "dangling.sqlite"
        dangling_db.symlink_to(self.tmp / "nonexistent_target.sqlite")
        live_link_db = self.tmp / "live_link.sqlite"
        live_link_db.symlink_to(target_sentinel)

        link_dir = self.tmp / "sym_dir"
        real_dir = self.tmp / "real_dir"
        real_dir.mkdir()
        link_dir.symlink_to(real_dir)

        wal_trap = self.tmp / "wal_trap" / "ledger.sqlite"
        wal_trap.parent.mkdir()
        Path(f"{wal_trap}-wal").symlink_to(target_sentinel)

        shm_trap = self.tmp / "shm_trap" / "ledger.sqlite"
        shm_trap.parent.mkdir()
        Path(f"{shm_trap}-shm").symlink_to(target_sentinel)

        for bad_db in (
            dangling_db,
            live_link_db,
            link_dir / "ledger.sqlite",
            wal_trap,
            shm_trap,
        ):
            with self.assertRaises(ValueError, msg=f"Expected symlink rejection for {bad_db}"):
                run_ledger.RunLedger(bad_db)

        self.assertEqual(target_sentinel.read_bytes(), b"UNTOUCHED")
        self.assertFalse((self.tmp / "nonexistent_target.sqlite").exists())

        # Tools API & CLI also reject symlink DB cleanly
        tool_res = tools.create_decision_gate(
            source="other",
            title="Test",
            question="Ok?",
            db_path=str(live_link_db),
        )
        self.assertEqual(tool_res["status"], "error")
        self.assertIn("symlink", tool_res["error"].lower())

        for subcmd in (["status", "--json"], ["needs-you", "--json"], ["gate", "resolve", "g1", "--decision", "approved", "--json"]):
            proc = self._run_crew(*subcmd, extra_env={"CREW_LEDGER_DB": str(live_link_db)})
            self.assertNotEqual(proc.returncode, 0, f"{subcmd} should fail on symlink DB")

        # Never launch a writer without a durable reservation.
        repo = _init_git_repo(self.tmp / "resilient_repo")
        self._set_shim_rules([{"action": "ok", "task_id": "T-SAFE"}])
        worker_proc = self._run_crew(
            "coder",
            "Task T-SAFE must stop before launch",
            cwd=repo,
            extra_env={"CREW_LEDGER_DB": str(live_link_db)},
        )
        self.assertNotEqual(worker_proc.returncode, 0, worker_proc.stderr)
        self.assertNotIn("manifest=ok", worker_proc.stdout)
        self.assertIn("ledger warning", worker_proc.stderr)
        self.assertEqual(target_sentinel.read_bytes(), b"UNTOUCHED")

    # --- 4. Auto Decision Gates & Habblaud / 2-line Stdout Compatibility ---

    def test_04_auto_decision_gates_and_habblaud_compat_via_cli(self) -> None:
        # 0 args, odd args, unknown role -> exit 2
        for bad_args in ((), ("coder",), ("nonexistent_role", "brief")):
            res = self._run_crew(*bad_args)
            self.assertEqual(res.returncode, 2, f"Expected exit 2 for {bad_args}: {res.stderr}")
            self.assertIn("usage: crew", res.stderr)

        repo = _init_git_repo(self.tmp / "gate_repo")
        self._set_custom_chains(
            {
                "code": [
                    {"engine": "codex", "model": "m-primary"},
                    {"engine": "agy", "model": "m-fallback"},
                ],
                "think": [{"engine": "codex", "model": "m-primary"}],
                "review": [{"engine": "codex", "model": "m-primary"}],
                "fast": [{"engine": "codex", "model": "m-primary"}],
                "ui": [{"engine": "codex", "model": "m-primary"}],
            }
        )

        # Case 1: Happy path -> exact 2 lines stdout + Habblaud events.jsonl schema
        self._set_shim_rules([{"prompt_contains": "T-HAPPY", "action": "ok", "summary": "Tính năng chạy tốt ✅"}])
        ok_proc = self._run_crew(
            "coder",
            "Task T-HAPPY (spec: /tmp/company-runs/demo-spec/spec.md). Goal: happy path",
            cwd=repo,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        ok_lines = ok_proc.stdout.splitlines()
        self.assertEqual(len(ok_lines), 2, f"Expected exactly 2 lines on stdout, got: {ok_proc.stdout!r}")
        compact_json = json.loads(ok_lines[0])
        self.assertEqual(compact_json["task_id"], "T-HAPPY")
        self.assertEqual(compact_json["status"], "completed")
        self.assertIn("manifests/", compact_json["evidence"])
        self.assertRegex(ok_lines[1], r"^crew: coder codex/m-primary \d+s manifest=ok$")

        ev_lines = [
            json.loads(ln)
            for ln in (self.runs_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertGreaterEqual(len(ev_lines), 2)
        start_ev = next(e for e in ev_lines if e["event"] == "start")
        end_ev = next(e for e in ev_lines if e["event"] == "end")
        for key in ("ts", "id", "pid", "role", "cwd", "title", "engine", "model"):
            self.assertIn(key, start_ev)
            self.assertIn(key, end_ev)
        self.assertEqual(end_ev["status"], "completed")
        self.assertTrue(end_ev["manifest_valid"])

        ledger = run_ledger.RunLedger(self.db_path)

        # Case 2: requires_decision=true (even when status='completed') -> worker_decision gate
        self._set_shim_rules(
            [
                {
                    "prompt_contains": "T-REQ-DEC",
                    "action": "ok",
                    "status": "completed",
                    "requires_decision": True,
                    "next_action": "Choose caching TTL: 5m or 1h?",
                }
            ]
        )
        dec_proc = self._run_crew(
            "coder",
            "Task T-REQ-DEC (spec: /tmp/company-runs/demo-spec/spec.md). Goal: decision",
            cwd=repo,
        )
        self.assertEqual(dec_proc.returncode, 1, dec_proc.stderr)
        self.assertEqual(ledger.get_task("demo-spec", "T-REQ-DEC")["status"], "needs_you")
        self.assertEqual(ledger.get_run("demo-spec")["status"], "waiting_decision")
        wd_gates = [
            g
            for g in ledger.list_needs_you(status="pending", source="worker_decision")["items"]
            if g["task_id"] == "T-REQ-DEC"
        ]
        self.assertEqual(len(wd_gates), 1)
        self.assertIn("caching TTL", wd_gates[0]["question"])

        # Case 3: status='blocked' with requires_decision=false -> worker_decision gate
        self._set_shim_rules(
            [
                {
                    "prompt_contains": "T-BLK",
                    "action": "ok",
                    "status": "blocked",
                    "requires_decision": False,
                    "summary": "Blocked pending schema approval",
                    "next_action": "Approve column drop?",
                }
            ]
        )
        blk_proc = self._run_crew(
            "coder",
            "Task T-BLK (spec: /tmp/company-runs/demo-spec/spec.md). Goal: blocked",
            cwd=repo,
        )
        self.assertEqual(blk_proc.returncode, 1, blk_proc.stderr)
        self.assertEqual(ledger.get_task("demo-spec", "T-BLK")["status"], "blocked")
        blk_gates = [
            g
            for g in ledger.list_needs_you(status="pending", source="worker_decision")["items"]
            if g["task_id"] == "T-BLK"
        ]
        self.assertEqual(len(blk_gates), 1)

        # Case 4: Same task fails 1st time -> NO worker_failure gate; 2nd time -> worker_failure gate
        self._set_shim_rules(
            [
                {
                    "prompt_contains": "T-RETRY-FAIL",
                    "action": "ok", "status": "failed",
                    "stderr": "unit test assertion failed",
                }
            ]
        )
        f1 = self._run_crew(
            "debugger",
            "Task T-RETRY-FAIL (spec: /tmp/company-runs/demo-spec/spec.md). Goal: fail twice",
            cwd=repo,
        )
        self.assertEqual(f1.returncode, 1)
        self.assertEqual(ledger.get_task("demo-spec", "T-RETRY-FAIL")["fail_count"], 1)
        self.assertEqual(ledger.list_needs_you(status="pending", source="worker_failure")["count"], 0)

        f2 = self._run_crew(
            "debugger",
            "Task T-RETRY-FAIL (spec: /tmp/company-runs/demo-spec/spec.md). Goal: fail twice",
            cwd=repo,
        )
        self.assertEqual(f2.returncode, 1)
        self.assertEqual(ledger.get_task("demo-spec", "T-RETRY-FAIL")["fail_count"], 2)
        wf_gates = [
            g
            for g in ledger.list_needs_you(status="pending", source="worker_failure")["items"]
            if g["task_id"] == "T-RETRY-FAIL"
        ]
        self.assertEqual(len(wf_gates), 1)

        # Case 5: Dirty git before failing -> must NOT fall back to agy, opens code_diff gate
        calls_log = self.fake_home / "shim_calls.jsonl"
        if calls_log.exists():
            calls_log.unlink()
        self._set_shim_rules(
            [
                {
                    "engine": "codex",
                    "prompt_contains": "T-DIRTY",
                    "action": "fail",
                    "dirty_file": "app.py",
                    "dirty_content": "VALUE = 999\n",
                    "stderr": "crashed mid-edit",
                },
                {
                    "engine": "agy",
                    "prompt_contains": "T-DIRTY",
                    "action": "ok",
                },
            ]
        )
        dirty_proc = self._run_crew(
            "coder",
            "Task T-DIRTY (spec: /tmp/company-runs/demo-spec/spec.md). Files: app.py",
            cwd=repo,
        )
        self.assertEqual(dirty_proc.returncode, 1)
        self.assertIn("files changed before failing; not falling back", dirty_proc.stdout)
        calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([c["engine"] for c in calls], ["codex"], "Must NOT fall back to agy when git is dirty")

        self.assertEqual(ledger.get_task("demo-spec", "T-DIRTY")["status"], "blocked")
        dirty_attempts = [a for a in ledger.list_attempts(window_hours=24.0) if a["task_id"] == "T-DIRTY"]
        self.assertEqual(len(dirty_attempts), 1)
        self.assertEqual(dirty_attempts[0]["outcome"], "scope_dirty")
        cd_gates = [
            g
            for g in ledger.list_needs_you(status="pending", source="code_diff")["items"]
            if g["task_id"] == "T-DIRTY"
        ]
        self.assertEqual(len(cd_gates), 1)

    # --- 5. PII & Secret Safety Across Worker Stderr / Manifest / Auto-Gates ---

    def test_05_pii_and_secret_redaction_in_worker_attempts_and_auto_gates(self) -> None:
        repo = _init_git_repo(self.tmp / "pii_worker_repo")
        self._set_custom_chains(
            {
                "code": [
                    {"engine": "codex", "model": "m1"},
                    {"engine": "agy", "model": "m2"},
                ],
                "think": [{"engine": "codex", "model": "m1"}],
                "review": [{"engine": "codex", "model": "m1"}],
                "fast": [{"engine": "codex", "model": "m1"}],
                "ui": [{"engine": "codex", "model": "m1"}],
            }
        )

        secrets = [
            "0912.345.678",
            "+84 901 234 567",
            "4968265841152141652",
            "1234567890123456",
            "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
            "AIzaSyD1234567890abcdefghijklmnopqrstuv",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "customer.secret@gmail.com",
        ]

        # A) Worker fails with PII/secrets in stderr (and succeeds on fallback with PII/secrets in next_action/summary)
        leaky_stderr = (
            "Auth failed Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 "
            "key=sk-proj-abcdefghijklmnopqrstuvwxyz123456 "
            "gkey=AIzaSyD1234567890abcdefghijklmnopqrstuv "
            "phone 0912.345.678 +84 901 234 567 uid: 4968265841152141652 "
            "customer.secret@gmail.com"
        )
        leaky_action = (
            "Approve calling 0912.345.678 (uid: 4968265841152141652) "
            "with sk-proj-abcdefghijklmnopqrstuvwxyz123456 and "
            "AIzaSyD1234567890abcdefghijklmnopqrstuv and "
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        )
        self._set_shim_rules(
            [
                {
                    "engine": "codex",
                    "prompt_contains": "T-PII-DEC",
                    "action": "fail",
                    "stderr": leaky_stderr,
                },
                {
                    "engine": "agy",
                    "prompt_contains": "T-PII-DEC",
                    "action": "ok",
                    "status": "blocked",
                    "requires_decision": True,
                    "summary": "Need approval for AIzaSyD1234567890abcdefghijklmnopqrstuv",
                    "next_action": leaky_action,
                },
                {
                    "prompt_contains": "T-PII-FAIL2",
                    "action": "ok",
                    "status": "failed",
                    "requires_decision": False,
                    "summary": "Failed for khach 1234567890123456 at 0912.345.678 sk-proj-abcdefghijklmnopqrstuvwxyz123456",
                    "next_action": "retry",
                },
                {
                    "engine": "codex",
                    "prompt_contains": "T-PII-STDOUT",
                    "action": "fail",
                    "stderr": "plain error",
                },
                {
                    "engine": "agy",
                    "prompt_contains": "T-PII-STDOUT",
                    "action": "fail",
                    "stdout_error_json": True,
                    "stderr": leaky_stderr,
                },
            ]
        )

        p1 = self._run_crew(
            "debugger",
            "Task T-PII-DEC (spec: /tmp/company-runs/pii-spec/spec.md). Goal: pii decision",
            cwd=repo,
        )
        self.assertEqual(p1.returncode, 1, p1.stderr)

        p_approval = self._run_crew(
            "--engine", "agy", "coder",
            "Task T-PII-DEC-REVIEW (spec: /tmp/company-runs/pii-spec/spec.md). Goal: pii decision",
            cwd=repo,
        )
        self.assertEqual(p_approval.returncode, 1, p_approval.stderr)
        p_stdout = self._run_crew(
            "--engine", "agy", "coder",
            "Task T-PII-STDOUT (spec: /tmp/company-runs/pii-spec/spec.md). Goal: pii stdout",
            cwd=repo,
        )
        self.assertEqual(p_stdout.returncode, 1)

        # Trigger 2 failures via valid manifest with status='failed' to open worker_failure gate with leaky summary
        f1 = self._run_crew(
            "debugger",
            "Task T-PII-FAIL2 (spec: /tmp/company-runs/pii-spec/spec.md). Goal: pii fail2",
            cwd=repo,
        )
        self.assertEqual(f1.returncode, 1, f1.stderr)
        f2 = self._run_crew(
            "debugger",
            "Task T-PII-FAIL2 (spec: /tmp/company-runs/pii-spec/spec.md). Goal: pii fail2",
            cwd=repo,
        )
        self.assertEqual(f2.returncode, 1, f2.stderr)

        # Also test dirty_scope failure with PEM + API key + phone in short stderr (code_diff gate)
        self._set_shim_rules(
            [
                {
                    "engine": "codex",
                    "prompt_contains": "T-PII-DIRTY",
                    "action": "fail",
                    "dirty_file": "app.py",
                    "dirty_content": "VALUE = 555\n",
                    "stderr": "crashed 0912.345.678 sk-proj-abcdefghijklmnopqrstuvwxyz123456 -----BEGIN PRIVATE KEY-----\\nABC",
                }
            ]
        )
        d1 = self._run_crew(
            "coder",
            "Task T-PII-DIRTY (spec: /tmp/company-runs/pii-spec/spec.md). Files: app.py",
            cwd=repo,
        )
        self.assertEqual(d1.returncode, 1)

        ledger = run_ledger.RunLedger(self.db_path)
        self.assertEqual(ledger.get_task("pii-spec", "T-PII-FAIL2")["fail_count"], 2)
        self.assertEqual(ledger.get_task("pii-spec", "T-PII-FAIL2")["status"], "failed")
        attempts = ledger.list_attempts(window_hours=24.0)
        for task_key, engine_key, outcome_key in (
            ("T-PII-DEC", "codex", "failed"),
            ("T-PII-STDOUT", "agy", "failed"),
            ("T-PII-DIRTY", "codex", "scope_dirty"),
        ):
            att = next(
                a
                for a in attempts
                if a["task_id"] == task_key and a["engine"] == engine_key and a["outcome"] == outcome_key
            )
            excerpt = att["error_excerpt"] or ""
            self.assertEqual(run_ledger.find_pii_or_secret_violations(excerpt), [], f"Leak in error_excerpt: {excerpt!r}")
            for secret in secrets:
                self.assertNotIn(secret, excerpt)

        gates = ledger.list_needs_you(status="all")["items"]
        self.assertEqual(len(gates), 5)
        self.assertTrue(any(g["task_id"]=="T-PII-STDOUT" and "outcome_unknown" in g["title"] for g in gates))
        self.assertEqual({g["source"] for g in gates}, {"worker_decision", "worker_failure", "code_diff"})
        for gate in gates:
            for field in ("title", "question", "repo_or_channel", "artifact_ref", "options_json"):
                val = gate.get(field) or ""
                self.assertEqual(
                    run_ledger.find_pii_or_secret_violations(val),
                    [],
                    f"PII/secret leak in gate.{field}: {val!r}",
                )
                for secret in secrets:
                    self.assertNotIn(secret, val)

    def test_06_dirty_scope_gate_sanitizes_before_slicing_160_chars(self) -> None:
        """Regression check for bin/crew:488 slicing tail[:160] before _safe_gate_text().

        If an engine fails after modifying files in scope and emits a secret spanning
        character index 160 in stderr, truncating before redaction leaks a partial
        secret prefix (e.g. 'sk-proj-1234567') into decision_gates.question.
        """
        repo = _init_git_repo(self.tmp / "dirty_boundary_repo")
        self._set_custom_chains({"code": [{"engine": "codex", "model": "m1"}]})

        secret_token = "sk-proj-1234567890abcdefghijklmnop"
        boundary_stderr = ("x" * 145) + secret_token
        self._set_shim_rules(
            [
                {
                    "engine": "codex",
                    "prompt_contains": "T-BOUNDARY",
                    "action": "fail",
                    "dirty_file": "app.py",
                    "dirty_content": "VALUE = 777\n",
                    "stderr": boundary_stderr,
                }
            ]
        )

        proc = self._run_crew(
            "coder",
            "Task T-BOUNDARY (spec: /tmp/company-runs/boundary-spec/spec.md). Files: app.py",
            cwd=repo,
        )
        self.assertEqual(proc.returncode, 1)

        ledger = run_ledger.RunLedger(self.db_path)
        cd_gates = ledger.list_needs_you(status="pending", source="code_diff")["items"]
        self.assertEqual(len(cd_gates), 1)
        question = cd_gates[0]["question"]
        self.assertNotIn(
            "sk-proj-1234567",
            question,
            f"Partial secret leaked into code_diff gate question due to pre-redaction slice: {question!r}",
        )

    # --- 6. tools.create_decision_gate PII/Secret Guard & Segment Aliases + First-Answer-Wins ---

    def test_07_create_and_resolve_decision_gate_pii_aliases_and_first_answer_wins(self) -> None:
        # Reject every PII/secret variant via both Python API and tools.py CLI
        rejected_cases = [
            ("dotted_phone", {"title": "Khách 0912.345.678", "question": "Duyệt?"}, "0912.345.678"),
            ("dotted_phone_039", {"title": "Gia hạn", "question": "Số 039.876.5432"}, "039.876.5432"),
            ("dashed_phone", {"title": "Gia hạn", "question": "Call 091-234-5678"}, "091-234-5678"),
            ("plus84_phone", {"title": "Gia hạn", "question": "Gọi +84912345678"}, "+84912345678"),
            ("plus84_spaced", {"title": "Gia hạn", "question": "Gọi +84 901 234 567"}, "+84 901 234 567"),
            ("plus84_dotted", {"title": "Gia hạn", "question": "Gọi +84.901.234.567"}, "+84.901.234.567"),
            ("hotline_in_gate", {"title": "Hotline", "question": "Số 0395.656.909"}, "0395.656.909"),
            ("uid_15_digits", {"title": "Zalo", "question": "zalo_uid=123456789012345"}, "123456789012345"),
            ("uid_20_digits", {"title": "Zalo", "question": "khách hàng 12345678901234567890"}, "12345678901234567890"),
            ("uid_json", {"title": "Zalo", "question": '{"userId": "4968265841152141652"}'}, "4968265841152141652"),
            ("uid_reverse", {"title": "Zalo", "question": "4968265841152141652 (zalo)"}, "4968265841152141652"),
            ("email_personal", {"title": "Email", "question": "Gửi khach.vip+1@gmail.com"}, "khach.vip+1@gmail.com"),
            ("api_key_sk", {"title": "Diff", "question": "OK?", "artifact_ref": "sk-proj-1234567890abcdefghijklmnop"}, "sk-proj-1234567890abcdefghijklmnop"),
            ("api_key_aiza", {"title": "Diff", "question": "Key AIzaSyD1234567890abcdefghijklmnopqrstuv"}, "AIzaSyD1234567890abcdefghijklmnopqrstuv"),
            ("github_pat", {"title": "Diff", "question": "PAT github_pat_11AAAAAA0123456789_abcdef1234567890"}, "github_pat_11AAAAAA0123456789_abcdef1234567890"),
            ("slack_tok", {"title": "Diff", "question": "Slack xoxb-1234567890-1234567890-abcdefghij"}, "xoxb-1234567890-1234567890-abcdefghij"),
            ("env_secret", {"title": "Diff", "question": "POSTIZ_API_KEY=realSecretKeyValue999"}, "realSecretKeyValue999"),
            ("dashed_098", {"title": "Zalo", "question": "Số 098-765-4321"}, "098-765-4321"),
            ("raw_84_phone", {"title": "Zalo", "question": "Số 84912345678"}, "84912345678"),
            ("pem_key", {"title": "Key", "question": "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"}, "MIIE"),
            ("bearer", {"title": "Auth", "question": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"}, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"),
            ("secret_in_options", {"title": "Opts", "question": "Pick?", "options": ["ok", "ghp_1234567890abcdefghij1234567890abcd"]}, "ghp_1234567890abcdefghij1234567890abcd"),
        ]

        with mock.patch.dict(os.environ, {"CREW_LEDGER_DB": str(self.db_path)}, clear=False):
            for label, fields, needle in rejected_cases:
                with self.subTest(case=label):
                    payload = {"source": "zalo_campaign", "repo_or_channel": "MORETECH_SUPPORT", **fields}
                    api_res = tools.create_decision_gate(**payload)
                    self.assertEqual(api_res["status"], "error", f"API should reject {label}")
                    self.assertNotIn(needle, api_res["error"])

                    cli_res = self._run_tools_cli("create_decision_gate", payload)
                    self.assertNotEqual(cli_res.returncode, 0, f"CLI should exit non-zero for {label}")
                    self.assertNotIn("Traceback", cli_res.stderr)
                    cli_json = json.loads(cli_res.stdout)
                    self.assertEqual(cli_json["status"], "error")
                    self.assertNotIn(needle, cli_json["error"])

            # Nothing must have been persisted
            self.assertEqual(tools.list_needs_you(status="all")["count"], 0)

            # Segment aliases & operational IDs MUST be allowed
            good_gate = tools.create_decision_gate(
                source="zalo_campaign",
                title="Duyệt chiến dịch segment_expiring_7d (queue_abc)",
                question="Gửi tin gia hạn cho segment_expiring_7d đối chiếu post_123 trên IG?",
                repo_or_channel="MORETECH_SUPPORT",
                options=["approved", "rejected"],
                run_id="moretech-cskh-01",
                task_id="Z1",
                artifact_ref="queue_abc",
            )
            self.assertEqual(good_gate["status"], "pending", good_gate)
            gate_id = good_gate["gate_id"]
            self.assertEqual(tools.list_runs_status()["needs_you_count"], 1)

            # Also allow post_123 & example/noreply email via tools.py CLI
            cli_good = self._run_tools_cli(
                "create_decision_gate",
                {
                    "source": "postiz_draft",
                    "title": "Duyệt nháp post_123 (noreply@moretech.vn)",
                    "question": "Lên lịch bài post_123 cho chiến dịch segment_expiring_7d?",
                    "repo_or_channel": "cmx6f1h9t0003sf7zzvljx9a9",
                    "artifact_ref": "post_123",
                },
            )
            self.assertEqual(cli_good.returncode, 0, cli_good.stderr)
            post_gate = json.loads(cli_good.stdout)
            self.assertEqual(post_gate["status"], "pending", post_gate)

            # First-answer-wins on resolve_decision_gate
            first = tools.resolve_decision_gate(
                gate_id,
                "approved",
                resolution="Duyệt gửi nhóm segment_expiring_7d",
                resolved_by="owner",
            )
            self.assertEqual(first["status"], "approved")
            self.assertFalse(first["already_resolved"])
            self.assertFalse(first["conflict"])

            # Run transitions back to active once its only pending gate is resolved
            self.assertEqual(run_ledger.RunLedger(self.db_path).get_run("moretech-cskh-01")["status"], "active")

            # Idempotent repeat with SAME decision does not overwrite resolution or resolved_by
            idem = tools.resolve_decision_gate(
                gate_id,
                "approved",
                resolution="Different resolution note",
                resolved_by="other_actor",
            )
            self.assertEqual(idem["status"], "approved")
            self.assertTrue(idem["already_resolved"])
            self.assertFalse(idem["conflict"])
            self.assertEqual(idem["resolution"], "Duyệt gửi nhóm segment_expiring_7d")
            self.assertEqual(idem["resolved_by"], "owner")

            # Conflicting decision does not overwrite
            conflict = tools.resolve_decision_gate(
                gate_id,
                "rejected",
                resolution="Override attempt",
                resolved_by="other_actor",
            )
            self.assertEqual(conflict["status"], "conflict")
            self.assertTrue(conflict["conflict"])
            self.assertEqual(conflict["existing_decision"], "approved")
            self.assertEqual(run_ledger.RunLedger(self.db_path).get_gate(gate_id)["status"], "approved")

            # PII in resolve resolution is also rejected without changing pending gate
            pii_resolve = tools.resolve_decision_gate(
                post_gate["gate_id"],
                "approved",
                resolution="Nhắn khách 0912345678",
            )
            self.assertEqual(pii_resolve["status"], "error")
            self.assertEqual(run_ledger.RunLedger(self.db_path).get_gate(post_gate["gate_id"])["status"], "pending")

    # --- 7. CLI Subcommands (Empty DB, Multi-Repo + MORETECH, Error Exits) ---

    def test_08_cli_subcommands_empty_multirepo_moretech_and_errors(self) -> None:
        # 1) Empty / non-existent DB: status/needs-you/health exit 0 & do NOT create DB; gate resolve exits non-zero
        self.assertFalse(self.db_path.exists())
        st_empty = self._run_crew("status", "--json")
        self.assertEqual(st_empty.returncode, 0, st_empty.stderr)
        st_empty_data = json.loads(st_empty.stdout)
        self.assertEqual(st_empty_data["running"], [])
        self.assertEqual(st_empty_data["recent_finished"], [])
        self.assertEqual(st_empty_data["needs_you_count"], 0)
        self.assertEqual(st_empty_data["needs_you"], [])
        self.assertEqual(st_empty_data["engine_health"]["summary"]["attempts_total"], 0)

        ny_empty = self._run_crew("needs-you", "--json")
        self.assertEqual(ny_empty.returncode, 0, ny_empty.stderr)
        self.assertEqual(json.loads(ny_empty.stdout)["count"], 0)

        hl_empty = self._run_crew("health", "--json")
        self.assertEqual(hl_empty.returncode, 0, hl_empty.stderr)
        self.assertEqual(json.loads(hl_empty.stdout)["status"], "ok")

        # Text modes on empty DB must also exit 0 without creating ledger DB
        for txt_cmd in (["status"], ["needs-you"], ["health"]):
            txt_empty = self._run_crew(*txt_cmd)
            self.assertEqual(txt_empty.returncode, 0, txt_empty.stderr)

        gate_missing_empty = self._run_crew("gate", "resolve", "gate_missing", "--decision", "approved", "--json")
        self.assertNotEqual(gate_missing_empty.returncode, 0)
        self.assertEqual(json.loads(gate_missing_empty.stdout)["status"], "not_found")
        self.assertFalse(self.db_path.exists(), "Read/missing-gate subcommands must not create ledger.sqlite")

        # 2) Seed multi-repo + MORETECH data
        repo_a = _init_git_repo(self.tmp / "repo-one")
        repo_b = _init_git_repo(self.tmp / "repo-two")
        repo_old = _init_git_repo(self.tmp / "repo-old")
        repo_a_symlink = self.tmp / "repo-one-link"
        repo_a_symlink.symlink_to(repo_a)

        ledger = run_ledger.RunLedger(self.db_path)
        ledger.ensure_run("run-repo-a", kind="engineering", repo_path=repo_a, title="Repo A Upgrade")
        ledger.record_task_start("run-repo-a", "T1", "coder")
        att_a = ledger.record_attempt_start("run-repo-a", "T1", "codex", "gpt-6.2-sol")
        ledger.record_attempt_finish(att_a, "ok", duration_ms=1100)

        ledger.ensure_run("run-repo-b", kind="engineering", repo_path=repo_b, title="Repo B Fix")
        ledger.record_task_start("run-repo-b", "T2", "qa")
        ledger.record_task_finish("run-repo-b", "T2", "completed", summary="All tests pass")

        ledger.ensure_run("run-repo-old", kind="engineering", repo_path=repo_old, title="Old Run")
        ledger.record_task_start("run-repo-old", "T0", "coder")
        ledger.record_task_finish("run-repo-old", "T0", "completed", summary="Old done")
        conn = ledger._open_connection()
        try:
            old_ts = 1_000_000.0
            conn.execute(
                "UPDATE runs SET updated_at = ?, completed_at = ? WHERE run_id = ?",
                (old_ts, old_ts, "run-repo-old"),
            )
        finally:
            conn.close()

        g_code = ledger.create_decision_gate(
            source="code_diff",
            title="Duyệt diff Repo A",
            question="Merge thay đổi vào main?",
            repo_or_channel=str(repo_a),
            options=["approved", "rejected"],
            run_id="run-repo-a",
            task_id="T1",
            artifact_ref="app.py",
        )
        g_postiz = ledger.create_decision_gate(
            source="postiz_draft",
            title="Duyệt bài IG MORETECH (post_123)",
            question="Lên lịch nháp Instagram tối nay?",
            repo_or_channel="cmx6f1h9t0003sf7zzvljx9a9",
            options=["approved", "rejected"],
            artifact_ref="post_123",
        )
        g_zalo = ledger.create_decision_gate(
            source="zalo_campaign",
            title="Chiến dịch gia hạn segment_expiring_7d",
            question="Đẩy đề xuất sang Bot MORETECH cho nhóm segment_expiring_7d?",
            repo_or_channel="MORETECH_SUPPORT",
            options=["approved", "rejected"],
            artifact_ref="queue_abc",
        )

        # crew status --json (multi-repo + MORETECH)
        st_full = self._run_crew("status", "--json")
        self.assertEqual(st_full.returncode, 0, st_full.stderr)
        st_data = json.loads(st_full.stdout)
        self.assertEqual(st_data["needs_you_count"], 3)
        self.assertEqual([r["run_id"] for r in st_data["running"]], ["run-repo-a"])
        self.assertEqual([r["run_id"] for r in st_data["recent_finished"]], ["run-repo-b"])
        self.assertEqual(len(st_data["needs_you"]), 3)

        # --repo filter works even when given a symlink path to the repo
        st_repo_a = self._run_crew("status", "--json", "--repo", str(repo_a_symlink))
        self.assertEqual(st_repo_a.returncode, 0, st_repo_a.stderr)
        st_a_data = json.loads(st_repo_a.stdout)
        self.assertEqual([r["run_id"] for r in st_a_data["runs"]], ["run-repo-a"])
        self.assertEqual(st_a_data["needs_you_count"], 1)

        # --all includes old >24h completed run
        st_all = self._run_crew("status", "--json", "--all")
        self.assertEqual(st_all.returncode, 0, st_all.stderr)
        self.assertIn("run-repo-old", [r["run_id"] for r in json.loads(st_all.stdout)["runs"]])

        # crew needs-you --json --source zalo_campaign
        ny_zalo = self._run_crew("needs-you", "--json", "--source", "zalo_campaign")
        self.assertEqual(ny_zalo.returncode, 0, ny_zalo.stderr)
        ny_zalo_data = json.loads(ny_zalo.stdout)
        self.assertEqual(ny_zalo_data["count"], 1)
        self.assertEqual(ny_zalo_data["pending_total"], 3)
        self.assertEqual(ny_zalo_data["items"][0]["gate_id"], g_zalo["gate_id"])
        self.assertEqual(ny_zalo_data["items"][0]["artifact_ref"], "queue_abc")

        # crew gate resolve: approve -> idempotent -> conflict (non-zero) -> PII note (non-zero) -> unknown (non-zero)
        r_ok = self._run_crew(
            "gate",
            "resolve",
            g_zalo["gate_id"],
            "--decision",
            "approved",
            "--note",
            "Đồng ý gửi chiến dịch",
            "--json",
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(json.loads(r_ok.stdout)["status"], "approved")

        r_idem = self._run_crew(
            "gate",
            "resolve",
            g_zalo["gate_id"],
            "--decision",
            "approved",
            "--note",
            "Khác",
            "--json",
        )
        self.assertEqual(r_idem.returncode, 0, r_idem.stderr)
        idem_data = json.loads(r_idem.stdout)
        self.assertTrue(idem_data["already_resolved"])
        self.assertEqual(idem_data["resolution"], "Đồng ý gửi chiến dịch")

        r_conf = self._run_crew(
            "gate",
            "resolve",
            g_zalo["gate_id"],
            "--decision",
            "rejected",
            "--json",
        )
        self.assertNotEqual(r_conf.returncode, 0)
        conf_data = json.loads(r_conf.stdout)
        self.assertEqual(conf_data["status"], "conflict")
        self.assertTrue(conf_data["conflict"])
        self.assertEqual(ledger.get_gate(g_zalo["gate_id"])["status"], "approved")

        # Reject PII in --note on pending gate
        r_pii = self._run_crew(
            "gate",
            "resolve",
            g_postiz["gate_id"],
            "--decision",
            "approved",
            "--note",
            "Gửi số 0912345678",
            "--json",
        )
        self.assertNotEqual(r_pii.returncode, 0)
        self.assertNotIn("0912345678", r_pii.stdout)
        self.assertEqual(ledger.get_gate(g_postiz["gate_id"])["status"], "pending")

        # Unknown gate & invalid decision exit non-zero
        r_missing = self._run_crew("gate", "resolve", "gate_unknown_999", "--decision", "approved", "--json")
        self.assertNotEqual(r_missing.returncode, 0)
        r_bad_dec = self._run_crew("gate", "resolve", g_code["gate_id"], "--decision", "bogus")
        self.assertNotEqual(r_bad_dec.returncode, 0)

        # CREW_WORKER=1 blocks subcommands too
        r_worker = self._run_crew("status", "--json", extra_env={"CREW_WORKER": "1"})
        self.assertNotEqual(r_worker.returncode, 0)
        self.assertIn("CREW_WORKER=1", r_worker.stderr)

    # --- 8. account_blocked vs quota_exceeded vs timeout & Chain ready_entry ---

    def test_09_account_blocked_vs_quota_vs_timeout_and_chain_ready_entry(self) -> None:
        repo = _init_git_repo(self.tmp / "health_repo")
        self._set_custom_chains(
            {
                "code": [
                    {"engine": "codex", "model": "m-blocked", "effort": "high"},
                    {"engine": "agy", "model": "m-quota"},
                    {"engine": "codex", "model": "m-healthy", "effort": "medium"},
                ],
                "think": [{"engine": "codex", "model": "m-healthy", "effort": "high"}],
                "review": [{"engine": "codex", "model": "m-healthy", "effort": "high"}],
                "fast": [{"engine": "codex", "model": "m-healthy", "effort": "medium"}],
                "ui": [{"engine": "codex", "model": "m-healthy", "effort": "high"}],
            },
            local_data={
                "roles": {
                    "security_reviewer": [
                        {"engine": "codex", "model": "m-blocked", "effort": "high"},
                        {"engine": "codex", "model": "m-healthy", "effort": "medium"},
                    ]
                }
            },
        )

        # Round 1:
        #   #1 m-blocked -> TOS/429 mixed message (must classify as account_blocked, NOT quota_exceeded!)
        #   #2 m-quota   -> 429 Resets in 2m (quota_exceeded, 120s cooldown)
        #   #3 m-healthy shares the blocked Codex group and is skipped for this task.
        self._set_shim_rules(
            [
                {
                    "engine": "codex",
                    "model": "m-blocked",
                    "action": "fail",
                    "stderr": "HTTP 429: Account disabled in this account due to violation of terms of service",
                },
                {
                    "engine": "agy",
                    "model": "m-quota",
                    "action": "fail",
                    "stderr": "earlier command output: account suspended\n"
                    + "normal command output\n" * 20
                    + "Individual quota reached. Resets in 2m.",
                },
                {
                    "engine": "codex",
                    "model": "m-healthy",
                    "action": "sleep",
                    "seconds": 30,
                },
            ]
        )
        p1 = self._run_crew(
            "coder",
            "Task T-HL1 (spec: /tmp/company-runs/health-spec/spec.md). Goal: classify failures",
            cwd=repo,
            extra_env={"CREW_TIMEOUT": "1s", "CREW_COOLDOWN": "15m", "CREW_BLOCKED_COOLDOWN": "4h"},
        )
        self.assertEqual(p1.returncode, 1)
        self.assertIn("outcome_unknown", p1.stdout)
        quota_proc = self._run_crew("--engine","agy","coder","Task T-QUOTA",cwd=repo)
        self.assertEqual(quota_proc.returncode,1)
        calls = self.fake_home / "shim_calls.jsonl"
        self.assertEqual([json.loads(line)["model"] for line in calls.read_text().splitlines()],
                         ["m-blocked", "m-quota"])
        timeout_result = self._run_crew(
            "--engine", "codex", "coder", "Task T-HL-TIMEOUT",
            cwd=repo, extra_env={"CREW_TIMEOUT": "1s"},
        )
        self.assertEqual(timeout_result.returncode, 1)
        self.assertEqual(json.loads(calls.read_text().splitlines()[-1])["model"], "m-healthy")

        # Verify cooldowns.json separates account_blocked (4h) vs quota_exceeded (2m) and omits timeout
        cds = json.loads((self.runs_dir / "cooldowns.json").read_text(encoding="utf-8"))
        self.assertIn("codex/m-blocked", cds)
        self.assertIn("agy/m-quota", cds)
        self.assertNotIn("codex/m-healthy", cds)
        self.assertEqual(cds["codex/m-blocked"]["outcome"], "account_blocked")
        self.assertEqual(cds["agy/m-quota"]["outcome"], "quota_exceeded")
        self.assertGreater(
            cds["codex/m-blocked"]["until"] - cds["agy/m-quota"]["until"],
            3.5 * 3600,
            "account_blocked cooldown must be much longer than quota_exceeded cooldown",
        )

        # Verify crew health --json separates counts and routes ready_entry to m-healthy
        h1 = self._run_crew("health", "--json", "--hours", "24")
        self.assertEqual(h1.returncode, 0, h1.stderr)
        hd = json.loads(h1.stdout)
        by_lbl = hd["models_by_label"]

        blk_m = by_lbl["codex/m-blocked"]
        self.assertEqual(blk_m["blocked_count"], 1)
        self.assertEqual(blk_m["quota_count"], 0)
        self.assertEqual(blk_m["timeout_count"], 0)
        self.assertEqual(blk_m["status"], "blocked")
        self.assertGreater(blk_m["cooldown_remaining_sec"], 3.5 * 3600)

        q_m = by_lbl["agy/m-quota"]
        self.assertEqual(q_m["quota_count"], 1)
        self.assertEqual(q_m["blocked_count"], 0)
        self.assertEqual(q_m["timeout_count"], 0)
        self.assertEqual(q_m["status"], "cooled_down")
        self.assertLessEqual(q_m["cooldown_remaining_sec"], 120.0)
        self.assertGreater(q_m["cooldown_remaining_sec"], 0.0)

        t_m = by_lbl["codex/m-healthy"]
        self.assertEqual(t_m["timeout_count"], 1)
        self.assertEqual(t_m["quota_count"], 0)
        self.assertEqual(t_m["blocked_count"], 0)
        self.assertEqual(t_m["cooldown_remaining_sec"], 0.0)
        self.assertEqual(t_m["status"], "healthy")

        code_chain = hd["chains"]["code"]
        self.assertEqual(code_chain["blocked_count"], 1)
        self.assertEqual(code_chain["cooled_count"], 1)
        self.assertEqual(code_chain["healthy_count"], 1)
        self.assertEqual(code_chain["ready_entry"]["label"], "codex/m-healthy")
        self.assertEqual(hd["chains"]["role:security_reviewer"]["ready_entry"]["label"], "codex/m-healthy")

        # Round 2: Subsequent `bin/crew coder` must skip m-blocked & m-quota directly to m-healthy
        calls_log = self.fake_home / "shim_calls.jsonl"
        if calls_log.exists():
            calls_log.unlink()
        self._set_shim_rules([{"engine": "codex", "model": "m-healthy", "action": "ok"}])
        p2 = self._run_crew(
            "coder",
            "Task T-HL2 (spec: /tmp/company-runs/health-spec/spec.md). Goal: skip cooled/blocked",
            cwd=repo,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        calls_round2 = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(
            [c["model"] for c in calls_round2],
            ["m-healthy"],
            "Should skip blocked & cooled entries directly to m-healthy",
        )

        ledger = run_ledger.RunLedger(self.db_path)
        t2_outcomes = [a["outcome"] for a in ledger.list_attempts(window_hours=24.0) if a["task_id"] == "T-HL2"]
        self.assertEqual(t2_outcomes.count("cooldown_skip"), 2)
        self.assertIn("ok", t2_outcomes)

        # Half-open fallback check when all entries in chain are cooled down:
        # must probe agy/m-quota (expires soonest) before codex/m-blocked (4h)
        h_report_now = engine_health.get_engine_health(
            window_hours=24.0,
            db_path=self.db_path,
            cooldowns_path=self.runs_dir / "cooldowns.json",
            chains_path=self.company_dir / "chains.json",
            chains_local_path=self.company_dir / "chains.local.json",
        )
        self.assertEqual(h_report_now["chains"]["code"]["ready_entry"]["label"], "codex/m-healthy")

        # Simulate m-healthy also hitting quota cooldown (longer than 2m) -> all entries cooled/blocked -> exhausted
        self._set_shim_rules([{"engine": "codex", "model": "m-healthy", "action": "fail", "stderr": "429 usage limit"}])
        p3 = self._run_crew(
            "coder",
            "Task T-HL3 (spec: /tmp/company-runs/health-spec/spec.md). Goal: exhaust chain",
            cwd=repo,
            extra_env={"CREW_COOLDOWN": "30m"},
        )
        self.assertEqual(p3.returncode, 1)
        h_exh = json.loads(self._run_crew("health", "--json").stdout)
        self.assertEqual(h_exh["chains"]["code"]["chain_status"], "exhausted")
        self.assertIsNone(h_exh["chains"]["code"]["ready_entry"])

        # Half-open probe on next call must try agy/m-quota (2m) first, NOT codex/m-blocked (4h)
        calls_log.unlink()
        self._set_shim_rules([{"engine": "agy", "model": "m-quota", "action": "ok"}])
        p4 = self._run_crew(
            "coder",
            "Task T-HL4 (spec: /tmp/company-runs/health-spec/spec.md). Goal: half-open probe",
            cwd=repo,
        )
        self.assertEqual(p4.returncode, 0, p4.stderr)
        calls_round4 = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([c["model"] for c in calls_round4], ["m-quota"])

    def test_work_levels_route_each_pair_and_keep_ledger_roles_bare(self):
        repo = _init_git_repo(self.tmp / "levels_repo")
        (self.company_dir / "chains.local.json").write_text(json.dumps({
            "roles": {role: [{"engine": "codex", "model": "local-override"}]
                      for role in ("coder", "security_reviewer")},
        }))
        calls = self.fake_home / "shim_calls.jsonl"
        for engine, expected in (("codex", {"gpt-6.1-terra", "gpt-6.2-sol"}),
                                 ("agy", {"gemini-4-hydrogen-medium", "gemini-4-neon-high"})):
            with self.subTest(engine=engine):
                calls.write_text("")
                proc = self._run_crew("--run", "work-" + engine, "--engine", engine, "coder:light", "Task L1",
                                      "coder:hard", "Task L2", cwd=repo)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual({json.loads(line)["model"] for line in calls.read_text().splitlines()}, expected)
        proc = self._run_crew("security_reviewer:light", "Task L3", "coder:normal", "Task L4",
                              "coder:check", "Task L5", cwd=repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bỏ qua mức light, dùng critical", proc.stderr)
        self.assertRegex(proc.stdout, r"security_reviewer codex/gpt-6\.3-astra .*manifest=ok")
        self.assertRegex(proc.stdout, r"coder codex/gpt-6\.1-terra .*manifest=ok")
        self.assertRegex(proc.stdout, r"coder codex/gpt-6\.2-sol .*manifest=ok")
        self._set_shim_rules([{"model": "gemini-4-neon-xhigh", "action": "fail", "stderr": "ordinary error"}])
        calls.write_text("")
        failed = self._run_crew("--engine", "agy", "coder:critical", "Task L6", cwd=repo)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual([json.loads(line)["model"] for line in calls.read_text().splitlines()], ["gemini-4-neon-xhigh"])
        self._set_shim_rules([])
        fallback = self._run_crew("--engine", "agy", "coder:critical", "Task L7", cwd=repo)
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertIn("manifest=ok recheck=yes", fallback.stdout)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT role FROM tasks WHERE task_id='L3'").fetchone(), ("security_reviewer",))
        events = [json.loads(line) for line in (self.runs_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual({(e["role"], e["level"]) for e in events if e["event"] == "start"},
                         {("coder", level) for level in ("light", "normal", "hard", "check", "critical")} |
                         {("security_reviewer", "critical")})
        invalid = self._run_crew("coder:unknown", "Task L8", cwd=repo)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("light, normal, hard, check, critical", invalid.stderr)

    # --- 9. publish_to_postiz record_gate & test_postiz_media.py Regression ---

    def test_10_publish_to_postiz_record_gate_and_postiz_media_regression(self) -> None:
        env_file = self.tmp / "postiz.env"
        cache_path = self.tmp / "media-cache.json"
        postiz_env = {
            **self.run_state_env,
            "POSTIZ_API_URL": "https://postiz.example.com",
            "POSTIZ_API_KEY": "test-api-key",
            "POSTIZ_ENV_FILE": str(env_file),
            "POSTIZ_MEDIA_CACHE": str(cache_path),
        }

        def fake_urlopen(req, timeout=None):
            if req.full_url.endswith("/integrations"):
                return _FakeHTTPResponse([{"id": "cmx6f1h9t0003sf7zzvljx9a9", "providerIdentifier": "instagram"}])
            if req.full_url.endswith("/posts"):
                return _FakeHTTPResponse([{"postId": "post-draft-901"}], status=201)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        had_httpx = "httpx" in sys.modules
        saved_httpx = sys.modules.get("httpx")
        sys.modules["httpx"] = None
        try:
            with mock.patch.dict(os.environ, postiz_env, clear=False), mock.patch.object(tools,"_postiz_authorize",return_value=None):
                with mock.patch.object(tools, "_postiz_urlopen", side_effect=fake_urlopen):
                    # 1) record_gate=False (default) must NOT touch ledger DB
                    res_no_gate = tools.publish_to_postiz(
                        integration_id="cmx6f1h9t0003sf7zzvljx9a9",
                        content="Bài nháp mặc định không tạo gate",
                        scheduled_at_iso="2026-12-20T09:00:00+07:00",
                        post_type="draft",
                    )
                    self.assertEqual(res_no_gate["status"], "success")
                    self.assertNotIn("gate_id", res_no_gate)
                    self.assertFalse(self.db_path.exists())

                    # 2) Placeholder API key + record_gate=True (dry_run) must NOT create DB/gate
                    with mock.patch.dict(os.environ, {"POSTIZ_API_KEY": "postiz-api-key-placeholder"}, clear=False):
                        res_dry = tools.publish_to_postiz(
                            integration_id="cmx6f1h9t0003sf7zzvljx9a9",
                            content="Dry run",
                            scheduled_at_iso="2026-12-20T09:00:00+07:00",
                            post_type="draft",
                            record_gate=True,
                        )
                        self.assertEqual(res_dry["status"], "warning")
                        self.assertFalse(self.db_path.exists())

                    # 3) record_gate=True + post_type='draft' opens postiz_draft gate
                    res_gated = tools.publish_to_postiz(
                        integration_id="cmx6f1h9t0003sf7zzvljx9a9",
                        content="Bài nháp chờ duyệt",
                        scheduled_at_iso="2026-12-20T09:00:00+07:00",
                        post_type="draft",
                        record_gate=True,
                    )
                    self.assertEqual(res_gated["status"], "success")
                    self.assertTrue(res_gated.get("gate_id", "").startswith("gate_"))

                    gates = tools.list_needs_you(status="pending", source="postiz_draft")
                    self.assertEqual(gates["count"], 1)
                    self.assertEqual(gates["items"][0]["gate_id"], res_gated["gate_id"])
                    self.assertEqual(gates["items"][0]["artifact_ref"], "post-draft-901")
                    self.assertEqual(gates["items"][0]["repo_or_channel"], "cmx6f1h9t0003sf7zzvljx9a9")

                    # 4) record_gate=True + post_type='schedule' must NOT create an extra gate
                    res_sched = tools.publish_to_postiz(
                        integration_id="cmx6f1h9t0003sf7zzvljx9a9",
                        content="Bài lên lịch",
                        scheduled_at_iso="2026-12-21T09:00:00+07:00",
                        post_type="schedule",
                        record_gate=True,
                    )
                    self.assertEqual(res_sched["status"], "success")
                    self.assertNotIn("gate_id", res_sched)
                    self.assertEqual(tools.list_needs_you(status="pending", source="postiz_draft")["count"], 1)
        finally:
            if had_httpx:
                sys.modules["httpx"] = saved_httpx
            else:
                sys.modules.pop("httpx", None)

        # 5) Regression: running test_postiz_media.py must pass without touching or creating ledger DB
        isolated_db = self.tmp / "postiz_reg_runs" / "ledger.sqlite"
        reg_proc = subprocess.run(
            [sys.executable, "-B", str(COMPANY_DIR / "test_postiz_media.py")],
            cwd=str(REPO_DIR),
            env=self._base_env(
                extra={
                    "CREW_RUNS_DIR": str(isolated_db.parent),
                    "CREW_LEDGER_DB": str(isolated_db),
                    "CREW_TRUSTED_HOOKS_PATH": str(isolated_db.parent / "trusted_hooks.json"),
                }
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(reg_proc.returncode, 0, f"{reg_proc.stdout}\n{reg_proc.stderr}")
        self.assertFalse(isolated_db.exists(), "test_postiz_media.py must not create ledger DB")


if __name__ == "__main__":
    unittest.main()
