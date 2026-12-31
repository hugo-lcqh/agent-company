"""Offline standalone tests for Jarvis shared durable memory.

Covers:
1. POSIX inter-process flock + in-process thread lock for `append_memory_note` across concurrent
   Codex/agy-style subprocesses, preserving 0o600 file/lock modes and 0o700 directories.
2. Strict scope isolation (`repo` per-repo slug vs `moretech`, plus `CREW_MORETECH=1` guards).
3. Symlink and non-regular file rejection on memory files, lock files, directories, and reads.
4. Line truncation (>100 lines): default head cap preserved, opt-in `recent=True` and
   `crew memory show --recent` for durable store files, and repo-committed head behavior preserved.

Run offline:
  python3 -B -m unittest company/test_shared_memory.py -v
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
COMPANY_DIR = Path(__file__).resolve().parent
CREW_BIN = REPO_DIR / "bin" / "crew"

if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

from lib import memory_guard

_CONCURRENT_APPENDER = """
import json, os, sys, time
from pathlib import Path
company_dir, mem_root, scope, repo_path, kind, tag, count_s, gate_file = sys.argv[1:9]
os.umask(0o000)  # Verify 0600/0700 enforcement even under permissive umask.
sys.path.insert(0, company_dir)
from lib import memory_guard
gate = Path(gate_file)
deadline = time.monotonic() + 10.0
while not gate.exists():
    if time.monotonic() > deadline:
        raise TimeoutError("start gate was not signaled")
    time.sleep(0.005)
for idx in range(int(count_s)):
    res = memory_guard.append_memory_note(
        scope, kind, f"{tag} entry #{idx:02d}",
        repo_path=repo_path or None, memory_root=mem_root, date_str="2026-04-20",
    )
    if res.get("status") != "ok" or not res.get("written"):
        print(json.dumps(res), file=sys.stderr)
        sys.exit(1)
"""


class SharedMemoryTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.runs_dir = self.tmp / "runs"
        self.memory_root = self.runs_dir / "memory"
        self.repo_a = self.tmp / "ws-a" / "shared-app"
        self.repo_b = self.tmp / "ws-b" / "shared-app"
        self.repo_a.mkdir(parents=True)
        self.repo_b.mkdir(parents=True)

    def tearDown(self) -> None:
        for root, dirs, files in os.walk(self.tmp, topdown=False):
            for name in files:
                p = Path(root) / name
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass
            for name in dirs:
                p = Path(root) / name
                if not p.is_symlink():
                    try:
                        os.chmod(p, 0o700)
                    except OSError:
                        pass
        self.tmp_obj.cleanup()

    def _env(self, *, moretech: bool = False) -> dict[str, str]:
        env = {
            "HOME": str(self.tmp / "home"),
            "PATH": os.environ.get("PATH", os.defpath),
            "CREW_COMPANY_DIR": str(COMPANY_DIR),
            "CREW_RUNS_DIR": str(self.runs_dir),
            "CREW_LEDGER_DB": str(self.runs_dir / "ledger.sqlite"),
        }
        if moretech:
            env["CREW_MORETECH"] = "1"
        return env

    def _crew_mem(
        self, args: list[str], *, cwd: Path | None = None, moretech: bool = False, flag: bool = False
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-B", str(CREW_BIN)] + (["--moretech"] if flag else []) + ["memory", *args]
        return subprocess.run(
            cmd, cwd=str(cwd or self.repo_a), env=self._env(moretech=moretech),
            capture_output=True, text=True, timeout=20, check=False,
        )

    def test_concurrent_subprocesses_preserve_all_notes_and_0600_modes(self) -> None:
        gate = self.tmp / "start.gate"
        workers = [f"codex-{i}" for i in range(4)] + [f"agy-{i}" for i in range(4)]
        per_worker = 8
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", _CONCURRENT_APPENDER, str(COMPANY_DIR),
                 str(self.memory_root), "repo", str(self.repo_a), "memory", tag, str(per_worker), str(gate)],
                env=self._env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for tag in workers
        ]
        gate.write_text("go\n", encoding="utf-8")

        failures = []
        for tag, proc in zip(workers, procs):
            out, err = proc.communicate(timeout=30)
            if proc.returncode != 0:
                failures.append(f"{tag} rc={proc.returncode}: {err or out}")
        self.assertEqual(failures, [])

        mem_file = memory_guard.resolve_memory_file("repo", "memory", repo_path=self.repo_a, memory_root=self.memory_root)
        lock_file = mem_file.parent / ".MEMORY.md.lock"
        lines = mem_file.read_text(encoding="utf-8").splitlines()
        expected = {f"[2026-04-20] {tag} entry #{idx:02d}" for tag in workers for idx in range(per_worker)}
        self.assertEqual(len(lines), len(expected))
        self.assertEqual(set(lines), expected)
        self.assertEqual(stat.S_IMODE(os.lstat(mem_file).st_mode), 0o600)
        self.assertTrue(lock_file.is_file() and not lock_file.is_symlink())
        self.assertEqual(stat.S_IMODE(os.lstat(lock_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(mem_file.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(self.memory_root).st_mode), 0o700)

        ctx = memory_guard.load_memory_context("repo", repo_path=self.repo_a, memory_root=self.memory_root)
        self.assertEqual(ctx["notes"], [])
        self.assertNotIn(".MEMORY.md.lock", ctx["context"])

    def test_concurrent_crew_cli_subprocesses_and_readers(self) -> None:
        env = self._env()
        tags = [f"cli-codex-{i}" for i in range(4)] + [f"cli-agy-{i}" for i in range(4)]
        writers = [
            (tag, subprocess.Popen(
                [sys.executable, "-B", str(CREW_BIN), "memory", "append", "--scope", "moretech",
                 "--kind", "decisions", "--date", "2026-04-20", "--text",
                 f"Decision {tag} (hotline 0395.656.909)", "--json"],
                cwd=str(self.repo_a), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
            for tag in tags
        ]
        readers = [
            subprocess.Popen(
                [sys.executable, "-B", str(CREW_BIN), "memory", "show", "--scope", "moretech", "--recent", "--json"],
                cwd=str(self.repo_a), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(3)
        ]

        for tag, proc in writers:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, f"{tag}: {err}")
            data = json.loads(out)
            self.assertEqual((data["status"], data["written"]), ("ok", True))
        for proc in readers:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, err)
            data = json.loads(out)
            self.assertEqual((data["scope"], data["recent"]), ("moretech", True))
            self.assertEqual(data["warnings"], [])
            for line in data["context"].splitlines():
                if "Decision cli-" in line:
                    self.assertIn(line, {f"[2026-04-20] Decision {tag} (hotline 0395.656.909)" for tag in tags})

        dec_file = memory_guard.resolve_memory_file("moretech", "decisions", memory_root=self.memory_root)
        lines = dec_file.read_text(encoding="utf-8").splitlines()
        expected = {f"[2026-04-20] Decision {tag} (hotline 0395.656.909)" for tag in tags}
        self.assertEqual(len(lines), len(expected))
        self.assertEqual(set(lines), expected)
        self.assertEqual(stat.S_IMODE(os.lstat(dec_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(dec_file.parent / ".DECISIONS.md.lock").st_mode), 0o600)

    def test_shop_tool_denies_repo_append(self) -> None:
        from unittest.mock import patch

        import tools

        with patch.dict(os.environ, {"CREW_MORETECH": "1", "CREW_RUNS_DIR": str(self.memory_root.parent)}):
            rejected = tools.append_memory_note("repo", "memory", "test", str(self.repo_a))
        self.assertFalse(rejected["written"])
        self.assertIn("moretech", rejected["error"])

    def test_moretech_scope_error_is_json(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(CREW_BIN), "--moretech", "memory", "show", "--scope", "repo", "--json"],
            cwd=self.repo_a, env=self._env(), capture_output=True, text=True, check=False, timeout=8,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--scope moretech", str(json.loads(result.stdout)))

    def test_lock_hardlinks_timeout_and_index_capacity(self) -> None:
        from unittest.mock import patch

        path = memory_guard.resolve_memory_file("moretech", "memory", memory_root=self.memory_root)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = path.parent / ".MEMORY.md.lock"
        original = path.parent / "unrelated"
        original.write_text("separate")
        original.chmod(0o644)
        os.link(original, lock)

        def append():
            memory_guard.append_memory_note("moretech", "memory", "Update", memory_root=self.memory_root)

        with self.assertRaises(ValueError):
            append()
        self.assertEqual(stat.S_IMODE(original.stat().st_mode), 0o644)
        lock.unlink()
        with lock.open("w") as held, patch.object(memory_guard, "_LOCK_TIMEOUT", 0.08):
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(TimeoutError):
                append()
        self.assertFalse(path.exists())
        path.write_bytes(b"x" * memory_guard.MAX_MEMORY_READ_BYTES)
        with self.assertRaisesRegex(ValueError, "maximum size"):
            append()
        self.assertEqual(path.stat().st_size, memory_guard.MAX_MEMORY_READ_BYTES)

    def test_posix_flock_blocks_external_process_and_tightens_lock_mode(self) -> None:
        mem_file = memory_guard.resolve_memory_file("moretech", "memory", memory_root=self.memory_root)
        mem_file.parent.mkdir(parents=True, mode=0o700)
        lock_file = mem_file.parent / ".MEMORY.md.lock"
        lock_file.write_text("", encoding="utf-8")
        os.chmod(lock_file, 0o644)

        hold_fd = os.open(str(lock_file), os.O_RDWR)
        try:
            fcntl.flock(hold_fd, fcntl.LOCK_EX)
            child = subprocess.Popen(
                [sys.executable, "-B", "-c",
                 ("import sys; sys.path.insert(0, sys.argv[1]); from lib import memory_guard; "
                  "wait = memory_guard.time.sleep; "
                  "memory_guard.time.sleep = lambda t: (print('waiting', flush=True), wait(t)); "
                  "assert memory_guard.append_memory_note('moretech', 'memory', 'After release', "
                 "memory_root=sys.argv[2], date_str='2026-04-20')['status'] == 'ok'"),
                 str(COMPANY_DIR), str(self.memory_root)],
                env=self._env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            import select

            self.assertTrue(select.select([child.stdout], [], [], 6)[0])
            self.assertEqual(child.stdout.readline().strip(), "waiting")
            self.assertIsNone(child.poll(), "append_memory_note did not wait for POSIX flock")
            mem_file.write_text("[2026-04-20] Holder entry\n", encoding="utf-8")
            os.chmod(mem_file, 0o600)
            fcntl.flock(hold_fd, fcntl.LOCK_UN)
        finally:
            os.close(hold_fd)

        out, err = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, f"{out} {err}")
        self.assertEqual(
            mem_file.read_text(encoding="utf-8").splitlines(),
            ["[2026-04-20] Holder entry", "[2026-04-20] After release"],
        )
        self.assertEqual(stat.S_IMODE(os.lstat(mem_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(lock_file).st_mode), 0o600)

    def test_in_process_thread_locking_and_note_lock_isolation(self) -> None:
        errors: list[Exception] = []
        barrier = threading.Barrier(12)

        def _worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                res = memory_guard.append_memory_note(
                    "repo", "note:shared_lock", f"Thread note #{idx:02d}",
                    repo_path=self.repo_a, memory_root=self.memory_root, date_str="2026-04-20",
                )
                if res["status"] != "ok":
                    errors.append(RuntimeError(str(res)))
            except (OSError, ValueError, RuntimeError) as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        note_file = memory_guard.resolve_memory_file("repo", "note:shared_lock", repo_path=self.repo_a, memory_root=self.memory_root)
        lines = note_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 12)
        self.assertEqual(set(lines), {f"[2026-04-20] Thread note #{i:02d}" for i in range(12)})
        self.assertEqual(stat.S_IMODE(os.lstat(note_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(note_file.parent / ".shared_lock.md.lock").st_mode), 0o600)
        ctx = memory_guard.load_memory_context("repo", repo_path=self.repo_a, memory_root=self.memory_root)
        self.assertEqual(ctx["notes"], ["shared_lock"])

    def test_scope_isolation_and_moretech_cli_guards(self) -> None:
        r_a = memory_guard.append_memory_note("repo", "memory", "MARKER_REPO_A", repo_path=self.repo_a, memory_root=self.memory_root, date_str="2026-04-20")
        r_b = memory_guard.append_memory_note("repo", "memory", "MARKER_REPO_B", repo_path=self.repo_b, memory_root=self.memory_root, date_str="2026-04-20")
        r_mt = memory_guard.append_memory_note("moretech", "memory", "MARKER_MT hotline 0395.656.909", memory_root=self.memory_root, date_str="2026-04-20")
        self.assertEqual((r_a["status"], r_b["status"], r_mt["status"]), ("ok", "ok", "ok"))
        self.assertNotEqual(Path(r_a["path"]).parent, Path(r_b["path"]).parent)

        ctx_a = memory_guard.load_memory_context("repo", repo_path=self.repo_a, memory_root=self.memory_root, recent=True)
        ctx_b = memory_guard.load_memory_context("repo", repo_path=self.repo_b, memory_root=self.memory_root, recent=True)
        ctx_mt = memory_guard.load_memory_context("moretech", memory_root=self.memory_root, recent=True)

        self.assertIn("MARKER_REPO_A", ctx_a["context"])
        self.assertNotIn("MARKER_REPO_B", ctx_a["context"])
        self.assertNotIn("MARKER_MT", ctx_a["context"])
        self.assertIn("MARKER_REPO_B", ctx_b["context"])
        self.assertNotIn("MARKER_REPO_A", ctx_b["context"])
        self.assertNotIn("MARKER_MT", ctx_b["context"])
        self.assertIn("MARKER_MT", ctx_mt["context"])
        self.assertNotIn("MARKER_REPO_A", ctx_mt["context"])
        self.assertNotIn("MARKER_REPO_B", ctx_mt["context"])

        blocked_repo = memory_guard.append_memory_note(
            "repo", "memory", "Hotline 0395.656.909 blocked in repo", repo_path=self.repo_a, memory_root=self.memory_root
        )
        self.assertEqual((blocked_repo["status"], blocked_repo["written"]), ("blocked", False))
        self.assertIn("vn_phone", blocked_repo["violations"])

        denied_show = self._crew_mem(["show", "--scope", "repo", "--recent", "--json"], flag=True)
        self.assertEqual(denied_show.returncode, 2)
        denied_append = self._crew_mem(["append", "--scope", "repo", "--kind", "memory", "--text", "Cross-scope"], moretech=True)
        self.assertEqual(denied_append.returncode, 2)
        allowed_mt = self._crew_mem(["show", "--scope", "moretech", "--recent", "--json"], flag=True)
        self.assertEqual(allowed_mt.returncode, 0, allowed_mt.stderr)
        mt_data = json.loads(allowed_mt.stdout)
        self.assertIn("MARKER_MT", mt_data["context"])
        self.assertNotIn("MARKER_REPO_A", mt_data["context"])

    def test_symlink_and_non_regular_rejection_on_lock_target_and_ancestors(self) -> None:
        mem_dir = memory_guard.resolve_memory_dir("moretech", memory_root=self.memory_root)
        mem_dir.mkdir(parents=True, mode=0o700)
        outside = self.tmp / "outside.txt"
        outside.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
        os.chmod(outside, 0o644)

        # Symlink at .MEMORY.md.lock -> rejected without modifying outside target
        os.symlink(outside, mem_dir / ".MEMORY.md.lock")
        with self.assertRaises(ValueError):
            memory_guard.append_memory_note("moretech", "memory", "No lock symlink", memory_root=self.memory_root)
        self.assertEqual(outside.read_text(encoding="utf-8"), "DO_NOT_TOUCH\n")
        self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o644)
        self.assertFalse((mem_dir / "MEMORY.md").exists())
        (mem_dir / ".MEMORY.md.lock").unlink()

        # Dangling symlink at .DECISIONS.md.lock -> rejected without creating target
        dangling = self.tmp / "never_created.lock"
        os.symlink(dangling, mem_dir / ".DECISIONS.md.lock")
        with self.assertRaises(ValueError):
            memory_guard.append_memory_note("moretech", "decisions", "No dangling lock", memory_root=self.memory_root)
        self.assertFalse(dangling.exists())
        (mem_dir / ".DECISIONS.md.lock").unlink()

        # Directory and FIFO at .MEMORY.md.lock -> rejected immediately without hanging
        (mem_dir / ".MEMORY.md.lock").mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            memory_guard.append_memory_note("moretech", "memory", "No dir lock", memory_root=self.memory_root)
        (mem_dir / ".MEMORY.md.lock").rmdir()

        os.mkfifo(mem_dir / ".MEMORY.md.lock")
        t0 = time.monotonic()
        with self.assertRaises(ValueError):
            memory_guard.append_memory_note("moretech", "memory", "No fifo lock", memory_root=self.memory_root)
        self.assertLess(time.monotonic() - t0, 1.0)
        (mem_dir / ".MEMORY.md.lock").unlink()

        # Symlink ancestor in memory_root -> rejected
        link_root = self.tmp / "link_mem_root"
        os.symlink(self.memory_root, link_root)
        with self.assertRaises(ValueError):
            memory_guard.append_memory_note("moretech", "memory", "No root symlink", memory_root=link_root)

        # Symlink at MEMORY.md -> rejected on API, CLI, and load; symlinked note excluded
        os.symlink(outside, mem_dir / "MEMORY.md")
        notes_dir = mem_dir / "notes"
        notes_dir.mkdir(mode=0o700)
        os.symlink(outside, notes_dir / "evil.md")
        with self.assertRaises(ValueError):
            memory_guard.append_memory_note("moretech", "memory", "No target symlink", memory_root=self.memory_root)
        cli_sym = self._crew_mem(["append", "--scope", "moretech", "--kind", "memory", "--text", "CLI", "--json"])
        self.assertEqual(cli_sym.returncode, 2)
        self.assertNotIn("Traceback", cli_sym.stderr)
        self.assertEqual(json.loads(cli_sym.stdout)["status"], "error")
        self.assertEqual(outside.read_text(encoding="utf-8"), "DO_NOT_TOUCH\n")

        ctx_sym = memory_guard.load_memory_context("moretech", memory_root=self.memory_root, recent=True)
        self.assertNotIn("DO_NOT_TOUCH", ctx_sym["context"])
        self.assertEqual(ctx_sym["notes"], [])
        self.assertTrue(any("symlink" in w.lower() for w in ctx_sym["warnings"]))

        # Repo-committed symlink escaping repo root stays blocked even with recent=True
        os.symlink(outside, self.repo_a / "MEMORY.md")
        ctx_esc = memory_guard.load_memory_context("repo", repo_path=self.repo_a, memory_root=self.memory_root, recent=True)
        self.assertNotIn("DO_NOT_TOUCH", ctx_esc["context"])
        self.assertTrue(any("escapes repository root" in w for w in ctx_esc["warnings"]))

        # Blocked hygiene entry never creates dirs or lock files
        fresh = self.tmp / "fresh_mem"
        blocked = memory_guard.append_memory_note("repo", "memory", "sk-proj-abcdefghijklmnopqrstuvwxyz123456", repo_path=self.repo_a, memory_root=fresh)
        self.assertEqual((blocked["status"], blocked["written"]), ("blocked", False))
        self.assertFalse(fresh.exists())

    def test_over_100_lines_durable_recent_vs_default_and_repo_committed(self) -> None:
        mem_file = memory_guard.resolve_memory_file("repo", "memory", repo_path=self.repo_a, memory_root=self.memory_root)
        mem_file.parent.mkdir(parents=True, mode=0o700)
        mem_file.write_text("\n".join(f"[2026-04-01] Durable memory #{i:03d}" for i in range(1, 116)) + "\n", encoding="utf-8")
        os.chmod(mem_file, 0o600)
        dec_file = memory_guard.resolve_memory_file("repo", "decisions", repo_path=self.repo_a, memory_root=self.memory_root)
        dec_file.write_text("\n".join(f"[2026-04-01] Durable decision #{i:03d}" for i in range(1, 111)) + "\n", encoding="utf-8")
        os.chmod(dec_file, 0o600)

        self.assertEqual(memory_guard.append_memory_note(
            "repo", "memory", "Newest memory #116 >>>>> $engineering",
            repo_path=self.repo_a, memory_root=self.memory_root, date_str="2026-04-20",
        )["status"], "ok")
        self.assertEqual(memory_guard.append_memory_note(
            "repo", "decisions", "Newest decision #111",
            repo_path=self.repo_a, memory_root=self.memory_root, date_str="2026-04-20",
        )["status"], "ok")
        (self.repo_a / "MEMORY.md").write_text(
            "\n".join(f"Committed line #{i:03d}" for i in range(1, 121)) + "\n", encoding="utf-8"
        )

        # Default (recent=False): legacy head cap preserved on both durable and repo-committed
        ctx_def = memory_guard.load_memory_context("repo", repo_path=self.repo_a, memory_root=self.memory_root, max_lines=100)
        by_def = {s["name"]: s for s in ctx_def["sources"]}
        self.assertFalse(ctx_def["recent"])
        self.assertIn("Durable memory #001", by_def["MEMORY.md"]["content"])
        self.assertIn("Durable memory #100", by_def["MEMORY.md"]["content"])
        self.assertNotIn("Newest memory #116", by_def["MEMORY.md"]["content"])
        self.assertIn("(16 more lines in MEMORY.md not loaded;", by_def["MEMORY.md"]["content"])
        self.assertIn("Committed line #001", by_def["repo:MEMORY.md"]["content"])
        self.assertNotIn("Committed line #120", by_def["repo:MEMORY.md"]["content"])

        # recent=True: durable store reads latest 100 lines; repo-committed keeps head 100 lines
        ctx_rec = memory_guard.load_memory_context(
            "repo", repo_path=self.repo_a, memory_root=self.memory_root, max_lines=100, escape_dollar=True, recent=True
        )
        by_rec = {s["name"]: s for s in ctx_rec["sources"]}
        mem_rec, dec_rec, repo_rec = by_rec["MEMORY.md"], by_rec["DECISIONS.md"], by_rec["repo:MEMORY.md"]
        self.assertTrue(ctx_rec["recent"])
        self.assertEqual((mem_rec["total_lines"], mem_rec["loaded_lines"], mem_rec["truncated_lines"]), (116, 100, 16))
        self.assertIn("(16 earlier lines in MEMORY.md not loaded; move details to notes/<topic>.md)", mem_rec["content"])
        self.assertNotIn("Durable memory #016", mem_rec["content"])
        self.assertIn("Durable memory #017", mem_rec["content"])
        self.assertIn("Newest memory #116", mem_rec["content"])
        self.assertIn("<<<<<<\n", mem_rec["content"])
        self.assertTrue(mem_rec["content"].endswith("\n>>>>>>"))
        self.assertNotIn("$", mem_rec["content"])
        self.assertIn(r"\u0024engineering", mem_rec["content"])

        self.assertEqual((dec_rec["total_lines"], dec_rec["loaded_lines"], dec_rec["truncated_lines"]), (111, 100, 11))
        self.assertNotIn("Durable decision #011", dec_rec["content"])
        self.assertIn("Durable decision #012", dec_rec["content"])
        self.assertIn("Newest decision #111", dec_rec["content"])

        self.assertEqual((repo_rec["total_lines"], repo_rec["loaded_lines"], repo_rec["truncated_lines"]), (120, 100, 20))
        self.assertIn("Committed line #001", repo_rec["content"])
        self.assertIn("Committed line #100", repo_rec["content"])
        self.assertNotIn("Committed line #101", repo_rec["content"])
        self.assertIn("(20 more lines in MEMORY.md not loaded;", repo_rec["content"])

        # CLI `crew memory show` default vs `--recent`
        cli_def = self._crew_mem(["show", "--scope", "repo", "--repo", str(self.repo_a), "--json"])
        self.assertEqual(cli_def.returncode, 0, cli_def.stderr)
        def_data = json.loads(cli_def.stdout)
        self.assertFalse(def_data["recent"])
        self.assertNotIn("Newest memory #116", def_data["context"])

        cli_rec = self._crew_mem(["show", "--scope", "repo", "--repo", str(self.repo_a), "--recent", "--json"])
        self.assertEqual(cli_rec.returncode, 0, cli_rec.stderr)
        rec_data = json.loads(cli_rec.stdout)
        self.assertTrue(rec_data["recent"])
        self.assertTrue(rec_data["wrap_untrusted"])
        self.assertIn("Newest memory #116", rec_data["context"])
        self.assertIn("Newest decision #111", rec_data["context"])
        self.assertIn("Committed line #001", rec_data["context"])
        self.assertNotIn("Committed line #120", rec_data["context"])

        # Exact 100 lines with recent=True has no truncation; non-bool recent raises ValueError
        mt_file = memory_guard.resolve_memory_file("moretech", "memory", memory_root=self.memory_root)
        mt_file.parent.mkdir(parents=True, mode=0o700)
        mt_file.write_text("\n".join(f"[2026-04-20] Exact #{i:03d}" for i in range(1, 101)) + "\n", encoding="utf-8")
        os.chmod(mt_file, 0o600)
        ctx_exact = memory_guard.load_memory_context("moretech", memory_root=self.memory_root, max_lines=100, recent=True)
        self.assertFalse(ctx_exact["truncated"])
        self.assertNotIn("earlier lines", ctx_exact["context"])
        with self.assertRaises(ValueError):
            memory_guard.load_memory_context("moretech", memory_root=self.memory_root, recent="yes")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
