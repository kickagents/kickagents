"""`pip install` ships a working bot: the helper programs are inside the package, user
files go to ~/.kickagents (never site-packages), and the metadata in pyproject.toml is
complete (read as text: tomllib is 3.11+)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import config, helpers  # noqa: E402
from agentbot.backends import codex, cursor  # noqa: E402


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class HelperTests(unittest.TestCase):
    def test_every_helper_is_a_file_inside_the_package(self):
        pkg = os.path.join(ROOT, "agentbot")
        for name in helpers.NAMES:
            path = helpers.path(name)
            self.assertTrue(os.path.isfile(path), path)
            self.assertTrue(path.startswith(pkg + os.sep), path)
        self.assertEqual(cursor.BRIDGE, helpers.path("acp_bridge"))
        self.assertEqual(codex.BRIDGE, helpers.path("codex_bridge"))
        with self.assertRaises(ValueError):
            helpers.path("../bin/bot")

    def test_no_code_in_the_package_looks_for_files_in_bin(self):
        hits = []
        for base, _dirs, files in os.walk(os.path.join(ROOT, "agentbot")):
            for f in files:
                if f.endswith(".py"):
                    with open(os.path.join(base, f), encoding="utf-8") as fh:
                        for line in fh:
                            # config.is_checkout() tells a checkout by its bin/bot.py
                            if re.search(r"""["']bin["']\s*,""", line) and "bot.py" not in line:
                                hits.append(f)
        self.assertEqual(hits, [], "locate helpers with agentbot.helpers.path(), not ROOT/bin")

    def test_a_helper_runs_from_an_installed_copy(self):
        """Copied to a fake site-packages (no bin/bot.py next to it), the MCP server still
        imports the package and answers."""
        with tempfile.TemporaryDirectory() as site:
            shutil.copytree(os.path.join(ROOT, "agentbot"), os.path.join(site, "agentbot"),
                            ignore=shutil.ignore_patterns("__pycache__"))
            script = os.path.join(site, "agentbot", "helpers", "approval_mcp.py")
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            r = subprocess.run([sys.executable, script], cwd=site, env=env,
                               input='{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\n',
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["result"]["tools"][0]["name"], "approve")
            self.assertFalse(config.is_checkout(site))


class AppDirTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.site = os.path.join(self.tmp, "site-packages")
        os.makedirs(self.site)
        self.home = os.path.join(self.tmp, "home")

    def test_a_checkout_keeps_its_files_next_to_the_code(self):
        self.assertTrue(config.is_checkout())
        self.assertEqual(config.app_dir(), config.ROOT)
        self.assertEqual(config.DEFAULT_SECRETS, os.path.join(config.ROOT, "secrets.env"))

    def test_an_install_keeps_its_files_in_the_home_folder(self):
        with mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}):
            self.assertEqual(config.app_dir(self.site), os.path.join(self.home, ".kickagents"))

    def test_pro_path_env_or_app_dir(self):
        self.assertEqual(config.pro_path({"KICKAGENTS_PRO_PATH": "/x/pro"}), "/x/pro")
        self.assertEqual(config.pro_path({}), os.path.join(config.app_dir(), "pro"))

    def test_install_reads_secrets_env_and_the_environment_wins(self):
        app = os.path.join(self.tmp, "app")
        os.makedirs(app)
        path = os.path.join(app, "secrets.env")
        with open(path, "w", encoding="utf-8") as f:
            f.write('export TG_BOT_TOKEN="from-file"\nexport TG_AGENT_PROJECTS="/p"\n')
        env = {"TG_AGENT_SECRETS_FILE": path, "TG_AGENT_PROJECTS": "/from-env"}
        added = config.load_app_env(env, root=self.site)
        self.assertEqual(added, ["TG_BOT_TOKEN"])
        self.assertEqual(env["TG_BOT_TOKEN"], "from-file")
        self.assertEqual(env["TG_AGENT_PROJECTS"], "/from-env")

    def test_install_without_secrets_env_sets_its_path_for_the_wizard(self):
        env = {}
        with mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}):
            self.assertEqual(config.load_app_env(env, root=self.site), [])
        self.assertEqual(env["TG_AGENT_SECRETS_FILE"],
                         os.path.join(self.home, ".kickagents", "secrets.env"))

    def test_install_creates_a_private_app_folder(self):
        with mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}):
            config.load_app_env({}, root=self.site)
        folder = os.path.join(self.home, ".kickagents")
        self.assertTrue(os.path.isdir(folder))
        if os.name != "nt":                                  # Windows: no Unix modes
            self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)

    def test_helpers_add_their_root_to_sys_path_only_when_missing(self):
        for name in helpers.NAMES:
            with open(helpers.path(name), encoding="utf-8") as f:
                self.assertIn("if _ROOT not in sys.path:\n    sys.path.insert(0, _ROOT)", f.read())

    def test_checkout_leaves_the_environment_alone(self):
        env = {}
        self.assertEqual(config.load_app_env(env), [])
        self.assertEqual(env, {})


class StartDirTests(unittest.TestCase):
    def test_a_foreign_start_dir_leaves_sys_path(self):
        from agentbot import __main__ as entry
        with tempfile.TemporaryDirectory() as d:
            path = ["", d, "/usr/lib/python3", config.ROOT]
            entry._drop_start_dir(path, cwd=d)
            self.assertEqual(path, ["/usr/lib/python3", config.ROOT])

    def test_the_repo_root_stays_when_started_from_it(self):
        from agentbot import __main__ as entry
        path = ["", config.ROOT, "/usr/lib/python3"]
        entry._drop_start_dir(path, cwd=config.ROOT)
        self.assertEqual(path, ["", config.ROOT, "/usr/lib/python3"])


class PyprojectTests(unittest.TestCase):
    def setUp(self):
        self.text = read("pyproject.toml")

    def test_pep_639_license_and_classifiers(self):
        self.assertIn('license = "FSL-1.1-MIT"', self.text)
        self.assertIn('license-files = ["LICENSE"]', self.text)
        self.assertIn('requires = ["setuptools>=77"]', self.text)
        for minor in range(9, 14):
            self.assertIn(f'"Programming Language :: Python :: 3.{minor}"', self.text)

    def test_typed_package(self):
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "agentbot", "py.typed")))
        self.assertIn('agentbot = ["py.typed"]', self.text)
        self.assertIn('"Typing :: Typed"', self.text)

    def test_entry_point_exists(self):
        m = re.search(r'^kickagents-bot = "([\w.]+):(\w+)"$', self.text, re.M)
        self.assertIsNotNone(m)
        module = __import__(m.group(1), fromlist=[m.group(2)])
        self.assertTrue(callable(getattr(module, m.group(2))))

    def test_every_subpackage_is_found(self):
        self.assertIn('include = ["agentbot*"]', self.text)
        for base, _dirs, files in os.walk(os.path.join(ROOT, "agentbot")):
            if "__pycache__" in base:
                continue
            self.assertIn("__init__.py", files, f"{base} is not a package: pip would drop it")


if __name__ == "__main__":
    unittest.main()
