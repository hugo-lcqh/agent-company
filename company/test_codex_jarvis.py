"""Exercise the real profile generator and crew CLI offline, with only Git on PATH."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from test_codex_provider import ENDPOINT, write_provider_config
from test_crew_and_tools import COMPANY_DIR, REPO_DIR, run_state_env


class CodexJarvisTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.home / "project"
        self.cwd.mkdir()
        self.runs = self.home / "runs"
        self.profile = self.home / ".codex/Codex-Jarvis.config.toml"
        self.skill = self.home / ".codex/skills/jarvis"
        self.company = self.home / ".claude/company"
        commands = self.home / "bin"
        commands.mkdir()
        (commands / "git").symlink_to(shutil.which("git"))
        self.env = {"HOME": str(self.home), "PATH": str(commands), **run_state_env(self.runs)}

    def configure(self, mode="apply", codex=True):
        source = (REPO_DIR / "install.sh").read_text().split("<<'PY'\n")[2].split("\nPY\n")[0]
        return subprocess.run([sys.executable, "-I", "-", str(REPO_DIR), str(self.home), mode,
                               "0", str(int(codex)), "0"], check=False, input=source, capture_output=True,
                              text=True, timeout=20, env=self.env)

    def install_profile(self):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = tomllib.loads(self.profile.read_text())
        self.env.update(profile["shell_environment_policy"]["set"])
        return profile

    def cli(self, *args):
        return subprocess.run([sys.executable, str(REPO_DIR / "bin/crew"), *args],
                              cwd=self.cwd, env=self.env, check=False, text=True, capture_output=True, timeout=15)

    def test_parallel_profiles_and_skill_lifecycle(self):
        preview = self.configure("dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(str(self.profile), preview.stdout)
        self.assertFalse(self.profile.exists())
        self.assertFalse(self.skill.is_symlink())
        profile = self.install_profile()
        original = tomllib.loads((self.profile.parent / "Jarvis.config.toml").read_text())
        self.assertEqual(original["developer_instructions"], (COMPANY_DIR / "dispatcher.md").read_text())
        self.assertNotIn("shell_environment_policy", original)
        self.assertEqual(profile["model"], "gpt-6.3-astra")
        self.assertEqual(profile["model_reasoning_effort"], "high")
        self.assertEqual(profile["shell_environment_policy"]["set"], {"CREW_CODEX_ONLY": "1"})
        for key in ("approval_policy", "sandbox_mode"):
            self.assertEqual(profile[key], original[key])
        self.assertTrue(self.skill.is_symlink())
        self.assertEqual(self.skill.resolve(), REPO_DIR / "skills/jarvis")
        skill = (self.skill / "SKILL.md").read_text()
        restricted = (self.skill / "references/codex-only.md").read_text()
        self.assertIn("references/codex-only.md", skill)
        self.assertIn('crew <role>[:<level>] "<brief>"', skill)
        self.assertIn("`crew quota`", skill)
        self.assertNotIn("--engine codex", skill)
        self.assertNotIn("--codex-only", skill)
        self.assertIn("--engine codex", restricted)
        self.assertIn("crew quota --codex-only", restricted)
        self.assertEqual(profile["developer_instructions"], original["developer_instructions"] + "\n\n" + restricted)
        for parent in (".claude/skills", ".gemini/config/skills"):
            self.assertFalse((self.home / parent / "jarvis").is_symlink())
        self.assertEqual(self.install_profile(), profile)
        self.assertFalse(list(self.profile.parent.glob("Codex-Jarvis.config.toml.bak-*")))
        removed = subprocess.run(["/bin/bash", str(REPO_DIR / "uninstall.sh"), "--yes"],
                                 env={**self.env, "PATH": os.defpath + ":" + str(Path(sys.executable).parent)},
                                 check=False, text=True, capture_output=True, timeout=20)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(self.profile.exists())
        self.assertFalse(self.skill.is_symlink())
        for name in ("Codex-Jarvis", "MORETECH-Jarvis", "MORETECH-Codex-Jarvis"):
            self.assertFalse((self.profile.parent / f"{name}.config.toml").exists())
            self.assertFalse((self.skill.parent / name.lower()).is_symlink())
        self.assertFalse((self.company / "moretech-dispatcher.md").is_symlink())

    def test_codex_menu_migrates_only_owned_department_links(self):
        menu = self.skill.parent
        menu.mkdir(parents=True)
        departments = {"agency", "marketing", "engineering"}
        public = {"jarvis", "codex-jarvis", "moretech-jarvis", "moretech-codex-jarvis"}
        for name in departments:
            (menu / name).symlink_to(REPO_DIR / "skills" / name)
        preview = self.configure("dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        for name in departments:
            self.assertIn(f"Would remove legacy link {menu / name}", preview.stdout)
            self.assertTrue((menu / name).is_symlink())

        for _ in range(2):
            self.install_profile()
            self.assertEqual({p.name for p in menu.iterdir()}, public)
        for name in departments:
            shared = self.company / "skills" / name / "SKILL.md"
            self.assertTrue(shared.samefile(REPO_DIR / "skills" / name / "SKILL.md"))
        for name in ("Jarvis", "Codex-Jarvis", "MORETECH-Jarvis", "MORETECH-Codex-Jarvis"):
            profile = tomllib.loads((self.profile.parent / f"{name}.config.toml").read_text())
            routes = departments - {"engineering"} if name.startswith("MORETECH-") else departments
            for route in routes:
                self.assertIn(f"~/.claude/company/skills/{route}/SKILL.md", profile["developer_instructions"])

    def test_codex_menu_preserves_custom_department_entries(self):
        menu = self.skill.parent
        custom = menu / "agency"
        custom.mkdir(parents=True)
        (custom / "SKILL.md").write_text("personal")
        (menu / "marketing").symlink_to(self.cwd)
        self.install_profile()
        self.assertEqual((custom / "SKILL.md").read_text(), "personal")
        self.assertEqual((menu / "marketing").resolve(), self.cwd)

    def test_no_codex_and_custom_profile(self):
        result = self.configure(codex=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.profile.exists())
        self.assertFalse(self.skill.is_symlink())
        self.profile.parent.mkdir(exist_ok=True)
        self.profile.write_text("# personal profile\n")
        result = self.configure()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("was not generated", result.stderr)
        self.assertEqual(self.profile.read_text(), "# personal profile\n")
        self.assertFalse(self.skill.is_symlink())

    def test_block_conflicting_engine_and_missing_model_before_launch(self):
        self.install_profile()
        result = self.cli("--engine", "agy", "coder", "Task A")
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("--engine codex", result.stderr)
        override = {"roles": {"coder": [{"engine": "agy", "model": "gemini-only"}]}}
        (self.company / "chains.local.json").write_text(json.dumps(override))
        for flags in ([], ["--engine", "codex"]):
            result = self.cli(*flags, "qa", "Task A", "coder", "Task B")
            self.assertEqual(result.returncode, 2, result)
            self.assertIn("no codex entry", result.stderr)
        self.assertFalse(self.runs.exists())
        catalog = self.cli()
        self.assertEqual(catalog.returncode, 2)
        self.assertNotIn("agy/", catalog.stderr)
        self.assertIn("unavailable", catalog.stderr)

    def attempted_models(self, *args):
        write_provider_config(self.home / ".codex")
        # No engine CLIs are installed in the isolated PATH. Each launch fails before writing files.
        result = self.cli(*args)
        self.assertEqual(result.returncode, 1, result)
        events = (self.runs / "events.jsonl").read_text().splitlines()
        return [(a["engine"], a["model"]) for a in map(json.loads, events) if a["event"] == "start"]

    def test_regular_jarvis_uses_the_full_configured_chain(self):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = self.attempted_models("coder:normal", "Task MIXED")
        chain = json.loads((self.company / "chains.json").read_text())["code"]
        self.assertEqual(actual, [(e["engine"], e["model"]) for e in chain])
        self.assertEqual([model.split("-")[0] for _, model in actual], ["gpt", "gemini", "claude"])

    def test_missing_cli_falls_back_only_within_codex(self):
        self.install_profile()
        actual = self.attempted_models("qa:check", "Task CHECK1")
        chain = json.loads((COMPANY_DIR / "chains.json").read_text())["check"]
        self.assertTrue(any(e["engine"] == "agy" for e in chain))
        self.assertTrue(actual)
        self.assertEqual(actual, [("codex", e["model"]) for e in chain if e["engine"] == "codex"])

    def shop_profile(self, name):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = tomllib.loads((self.profile.parent / f"{name}.config.toml").read_text())
        self.env.update(profile["shell_environment_policy"]["set"])
        self.assertEqual(self.env["CREW_MORETECH"], "1")
        self.assertNotIn("mcp_servers", profile)
        policy = (self.company / "moretech-dispatcher.md").read_text()
        self.assertIn(policy.split("## Dữ liệu")[1], profile["developer_instructions"])
        for skill in ("codex-jarvis", "moretech-jarvis", "moretech-codex-jarvis"):
            self.assertEqual((self.skill.parent / skill).resolve(), REPO_DIR / "skills" / skill)
        return profile["developer_instructions"]

    def test_shop_scope_before_launch(self):
        self.install_profile()
        for params in [("sales_consultant", "A"), ("--run", "other", "content", "A"),
                       ("--run", "moretech-test", "content", "A", "coder:light", "B"),
                       ("--run", "moretech-test", "researcher", "A"),
                       ("--run", "moretech-test-research", "researcher", "A", "content", "B"),
                       ("gate", "resolve", "g", "approved"), ("memory", "show", "--scope", "repo")]:
            result = self.cli("--moretech", *params)
            self.assertEqual(result.returncode, 2, result)
        self.assertFalse(self.runs.exists())

    def test_shop_mixed_workers(self):
        self.assertIn("crew --moretech --run", self.shop_profile("MORETECH-Jarvis"))
        self.assertEqual(self.cli("--run", "moretech-test", "coder", "A").returncode, 2)
        actual = self.attempted_models("--run", "moretech-test", "sales_consultant:normal", "Task SALES")
        self.assertEqual([m.split("-")[0] for _, m in actual], ["gpt", "gemini", "claude"])

    def test_shop_codex_only_workers(self):
        self.assertIn("crew --moretech --engine codex --run", self.shop_profile("MORETECH-Codex-Jarvis"))
        self.assertEqual(self.cli("--engine", "agy", "--run", "moretech-test", "content", "A").returncode, 2)
        actual = self.attempted_models("--run", "moretech-test-research", "researcher:check", "Task CHECK")
        chain = json.loads((COMPANY_DIR / "chains.json").read_text())["check"]
        self.assertTrue(actual)
        self.assertEqual(actual, [("codex", e["model"]) for e in chain if e["engine"] == "codex"])

    def test_all_dispatchers_pin_the_worker_provider_on_install_and_reinstall(self):
        for _ in range(2):
            self.install_profile()
            for name in ("Jarvis", "Codex-Jarvis", "MORETECH-Jarvis", "MORETECH-Codex-Jarvis"):
                with self.subTest(profile=name):
                    config = tomllib.loads((self.profile.parent / f"{name}.config.toml").read_text())
                    self.assertEqual(config["model_provider"], "huynhhao-server")
                    self.assertEqual(config["openai_base_url"], ENDPOINT)

    def test_quota_reports_the_actual_dispatcher_separately_from_worker_config(self):
        home = self.home / ".codex"
        write_provider_config(home)
        self.env.update(CODEX_HOME=str(home), CODEX_THREAD_ID="old-thread")
        db = sqlite3.connect(home / "state_5.sqlite")
        try:
            db.execute("CREATE TABLE threads(id TEXT, model_provider TEXT)")
            db.executemany("INSERT INTO threads VALUES (?, ?)",
                           [("old-thread", "openai"), ("new-thread", "huynhhao-server")])
            db.commit()
        finally:
            db.close()
        for thread, provider in [("old-thread", "openai"), ("new-thread", "huynhhao-server"), ("unknown", None)]:
            self.env["CODEX_THREAD_ID"] = thread
            result = self.cli("quota", "--json", "--codex-only")
            self.assertEqual(result.returncode, 0, result.stderr)
            info = json.loads(result.stdout)["codex"]
            self.assertEqual(info.get("dispatcher_provider"), provider)
            self.assertEqual(info["provider"], "huynhhao-server")
            self.assertFalse(info["account_limits_used_for_routing"])
            self.assertEqual("phiên điều phối Codex" in result.stderr, provider == "openai")

    def test_quota_in_profile_and_regular_shell(self):
        self.install_profile()
        for flags in ([], ["--codex-only"]):
            result = self.cli("quota", "--json", *flags)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("codex", json.loads(result.stdout))
            self.assertNotIn("agy", json.loads(result.stdout))
            self.env.pop("CREW_CODEX_ONLY", None)
        result = self.cli("quota", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agy", json.loads(result.stdout))
