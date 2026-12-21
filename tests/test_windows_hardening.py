"""Windows hardening, checked on any system by switching oscompat.IS_WINDOWS:

- a prompt too long for the Windows command line goes to stdin (or a clear message);
- secrets get an owner-only ACL outside the user's profile;
- `start.ps1 stop` checks the pid is still the bot and stays stopped (logs/stopped).
"""

import dataclasses
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import agent, backends, envfile, oscompat, persist  # noqa: E402
from agentbot.config import Config  # noqa: E402
from agentbot.state import ChatState  # noqa: E402

TMP = "/tmp" if os.name != "nt" else tempfile.gettempdir()


def cfg(**kw):
    c = Config(
        bot_token="x", allowed_ids={1}, start_dir=TMP, home_dir=TMP,
        default_backend="", permission_mode="acceptEdits", allowed_tools="", disallowed_tools="",
        max_budget_usd="", timeout_sec=0, max_prompt_len=8000, stream_flush_sec=3.0,
        tg_style="", log_path=os.path.join(TMP, "x.log"), claude_bin="claude",
        cursor_bin="cursor-agent", codex_bin="codex", api="https://api/",
    )
    return dataclasses.replace(c, **kw)


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *rel.split("/")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def windows(limit=None):
    """IS_WINDOWS on, resolve_argv left as is (no PATH lookups here)."""
    patches = [mock.patch.object(oscompat, "IS_WINDOWS", True),
               mock.patch.object(oscompat, "resolve_argv", side_effect=lambda a: list(a))]
    if limit is not None:
        patches.append(mock.patch.object(oscompat, "CMDLINE_LIMIT", limit))
    return patches


class _Patched:
    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


# -- F5: the command line limit ---------------------------------------------------------

class CmdlineTests(unittest.TestCase):
    def test_never_too_long_off_windows(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertEqual(oscompat.cmdline_too_long(["claude", "-p", "x" * 100000]), 0)

    def test_windows_measures_the_quoted_line(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", True):
            self.assertEqual(oscompat.cmdline_too_long(["claude", "-p", "short"]), 0)
            n = oscompat.cmdline_too_long(["claude", "-p", "a b" * 20000])
        self.assertEqual(n, len('claude -p "') + 60000 + 1)
        self.assertGreater(n, oscompat.CMDLINE_LIMIT)
        self.assertLess(oscompat.CMDLINE_LIMIT, 32767)


class StdinArgvTests(unittest.TestCase):
    def test_claude_drops_the_prompt_argument(self):
        st = ChatState(cwd="/repo")
        argv = backends.get("claude").build_argv(cfg(), "PROMPT", "/repo", "S1", st)
        out = backends.get("claude").stdin_argv(argv, "PROMPT")
        self.assertNotIn("PROMPT", out)
        self.assertEqual(out[:3], ["claude", "-p", "--output-format"])
        self.assertEqual(argv[:-2], out)                          # `-- PROMPT` dropped
        self.assertEqual(backends.get("claude").stdin_argv(
            ["claude", "-p", "PROMPT", "--verbose"], "PROMPT"), ["claude", "-p", "--verbose"])

    def test_codex_exec_reads_dash(self):
        st = ChatState(cwd="/repo")
        c = cfg(approvals=False)
        argv = backends.get("codex").build_argv(c, "PROMPT", "/repo", "T1", st)
        out = backends.get("codex").stdin_argv(argv, "PROMPT")
        self.assertEqual(out, argv[:-1] + ["-"])
        self.assertEqual(out[:4], ["codex", "exec", "resume", "T1"])
        self.assertEqual(out[-2:], ["--", "-"])          # still after the separator

    def test_bridges_accept_the_older_two_token_prompt(self):
        self.assertEqual(backends.base.bridge_stdin_argv(
            ["py", "b.py", "--prompt", "P", "--", "x"], "P"),
            ["py", "b.py", "--prompt-stdin", "--", "x"])
        self.assertIsNone(backends.base.bridge_stdin_argv(["py", "--", "--prompt", "P"], "P"))

    def test_bridges_take_prompt_stdin(self):
        st = ChatState(cwd="/repo")
        for name in ("codex", "cursor"):
            b = backends.get(name)
            argv = b.build_argv(cfg(approvals=True), "PROMPT", "/repo", None, st)
            self.assertTrue(b.live_approvals(cfg(approvals=True)))
            out = b.stdin_argv(argv, "PROMPT")
            self.assertNotIn("PROMPT", out, name)
            self.assertIn("--prompt-stdin", out[:out.index("--")], name)
            self.assertNotIn("--prompt", out, name)
            self.assertEqual(out[out.index("--"):], argv[argv.index("--"):], name)

    def test_cursor_print_mode_cannot(self):
        st = ChatState(cwd="/repo")
        b = backends.get("cursor")
        argv = b.build_argv(cfg(approvals=False), "PROMPT", "/repo", None, st)
        self.assertIsNone(b.stdin_argv(argv, "PROMPT"))

    def test_bridge_parse_reads_utf8_stdin(self):
        for name in ("acp_bridge", "codex_bridge"):
            mod = _load(name + "_t", "agentbot/helpers/" + name + ".py")
            text = "line one\nline two: café ✓"
            fake = mock.Mock(buffer=io.BytesIO(text.encode("utf-8")))
            with mock.patch.object(mod.sys, "stdin", fake):
                args, agent_argv = mod.parse(["--cwd", "/r", "--prompt-stdin", "--", "x", "y"])
            self.assertEqual(args.prompt, text, name)
            self.assertEqual(agent_argv, ["x", "y"])
            args, _ = mod.parse(["--cwd", "/r", "--prompt", "hi", "--", "x"])
            self.assertEqual(args.prompt, "hi")
            # what the backends pass: one token, so a prompt that looks like an option
            # stays the prompt
            for prompt in ("-x", "--help", "- fix the list", "--"):
                args, agent_argv = mod.parse(["--cwd", "/r", "--prompt=" + prompt, "--", "x"])
                self.assertEqual((args.prompt, agent_argv), (prompt, ["x"]), (name, prompt))


class FitCommandLineTests(unittest.TestCase):
    def setUp(self):
        self.st = ChatState(cwd="/repo")
        self.long = "x" * 40000

    def test_posix_unchanged_even_when_long(self):
        b = backends.get("claude")
        argv = b.build_argv(cfg(), self.long, "/repo", None, self.st)
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            out, stdin, err = agent.fit_command_line(b, argv, self.long)
        self.assertEqual((out, stdin, err), (argv, None, None))

    def test_windows_short_prompt_stays_in_argv(self):
        b = backends.get("claude")
        argv = b.build_argv(cfg(), "hi", "/repo", None, self.st)
        with _Patched(windows()):
            out, stdin, err = agent.fit_command_line(b, argv, "hi")
        self.assertEqual((out, stdin, err), (argv, None, None))

    def test_windows_long_prompt_moves_to_stdin(self):
        for name, c in (("claude", cfg()), ("codex", cfg(approvals=False)),
                        ("codex", cfg(approvals=True)), ("cursor", cfg(approvals=True))):
            b = backends.get(name)
            argv = b.build_argv(c, self.long, "/repo", None, self.st)
            with _Patched(windows()):
                out, stdin, err = agent.fit_command_line(b, argv, self.long)
            self.assertIsNone(err, name)
            self.assertEqual(stdin, self.long, name)
            self.assertNotIn(self.long, out, name)

    def test_windows_cursor_print_mode_gets_a_clear_message(self):
        b = backends.get("cursor")
        argv = b.build_argv(cfg(approvals=False), self.long, "/repo", None, self.st)
        with _Patched(windows()):
            out, stdin, err = agent.fit_command_line(b, argv, self.long)
        self.assertIsNone(out)
        self.assertIn("too long for Windows", err)
        self.assertIn(str(oscompat.CMDLINE_LIMIT), err)
        self.assertNotIn("not found", err)

    def test_still_too_long_after_moving_gets_the_message(self):
        b = backends.get("claude")
        argv = b.build_argv(cfg(), "hi", "/repo", None, self.st)
        with _Patched(windows(limit=5)):
            out, stdin, err = agent.fit_command_line(b, argv, "hi")
        self.assertIsNone(out)
        self.assertIn("too long for Windows", err)


STDIN_ECHO = (
    "import json, sys\n"
    "data = sys.stdin.buffer.read().decode('utf-8')\n"
    "print(json.dumps({'type': 'result', 'result': 'GOT %d %s %s' % (len(data), "
    "'\\r' in data, data[-6:])}))\n"
)


class StdinEchoBackend(backends.Backend):
    name = "fake"

    def build_argv(self, cfg, prompt, cwd, session, st):
        return [sys.executable, "-c", STDIN_ECHO, prompt]

    def stdin_argv(self, argv, prompt):
        return argv[:-1] if argv[-1] == prompt else None

    def handle_event(self, o, sink):
        if o.get("type") == "result":
            sink.result = o
            sink.answer = o.get("result", "")


class FakeTG:
    def __init__(self):
        self.sent = []

    def send(self, chat_id, text):
        self.sent.append(text)


class RunnerStdinTests(unittest.TestCase):
    def test_the_agent_reads_the_whole_prompt_from_stdin(self):
        prompt = ("line\n" * 2000) + "END✓"
        tg = FakeTG()
        with _Patched(windows(limit=1000)), \
                mock.patch.object(oscompat, "popen_kwargs", return_value={}), \
                mock.patch.object(oscompat, "track"):
            _sid, err = agent.run_stream(tg, cfg(send_generated_files=False), StdinEchoBackend(), prompt, TMP, None, 1,
                                         ChatState(cwd=TMP))
        self.assertIsNone(err)
        want = f"GOT {len(prompt)} False {prompt[-6:]}"
        self.assertTrue(any(want in s for s in tg.sent), tg.sent)

    def test_posix_passes_no_stdin(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False), \
                mock.patch.object(agent.subprocess, "Popen", side_effect=FileNotFoundError):
            with mock.patch.object(agent, "CLI_LAUNCH_RETRY_SEC", 0):
                r = agent.Runner(FakeTG(), cfg(), StdinEchoBackend(), "hi", TMP, None, 1,
                                 ChatState(cwd=TMP))
                _sid, err = r.run()
            self.assertIn("not found", err)
            for call in agent.subprocess.Popen.call_args_list:
                self.assertNotIn("stdin", call.kwargs)


# -- F10: owner-only files -----------------------------------------------------------------

class PrivateAclTests(unittest.TestCase):
    def setUp(self):
        oscompat._USER.clear()
        self.addCleanup(oscompat._USER.clear)

    def _run(self, returncode=0):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if argv[0] == "whoami":
                return mock.Mock(stdout='"pc\\owner","S-1-5-21-1-2-3-1001"\r\n', returncode=0)
            return mock.Mock(stdout="", stderr="Access is denied." if returncode else "",
                             returncode=returncode)
        return calls, run

    def test_posix_chmod_unchanged(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False), \
                mock.patch("os.chmod") as chmod, mock.patch("subprocess.run") as run:
            oscompat.make_private("x", 0o600)
        chmod.assert_called_once_with("x", 0o600)
        run.assert_not_called()

    def test_outside_the_profile_owner_and_system_only(self):
        calls, run = self._run()
        with tempfile.NamedTemporaryFile() as f, \
                mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.dict(os.environ, {"USERPROFILE": "/nonexistent-profile"}), \
                mock.patch("os.chmod") as chmod, mock.patch("subprocess.run", side_effect=run):
            oscompat.make_private(f.name)
        chmod.assert_not_called()
        self.assertEqual(calls[-1], ["icacls", f.name, "/inheritance:r", "/grant:r",
                                     "*S-1-5-21-1-2-3-1001:(F)", "*S-1-5-18:(F)"])

    def test_folders_pass_the_rights_on(self):
        calls, run = self._run()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.dict(os.environ, {"USERPROFILE": "/nonexistent-profile"}), \
                mock.patch("subprocess.run", side_effect=run):
            oscompat.make_private(d, 0o700)
        self.assertIn("*S-1-5-18:(OI)(CI)(F)", calls[-1])

    def test_inside_the_profile_nothing_runs(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.dict(os.environ, {"USERPROFILE": home}), \
                mock.patch("subprocess.run") as run, mock.patch("os.chmod") as chmod:
            oscompat.make_private(os.path.join(home, "kickagents", "secrets.env"))
        run.assert_not_called()
        chmod.assert_not_called()

    def test_profile_prefix_is_not_enough(self):
        with mock.patch.dict(os.environ, {"USERPROFILE": "/home/ann"}):
            self.assertFalse(oscompat._in_profile("/home/anna/secrets.env"))
            self.assertTrue(oscompat._in_profile("/home/ann/k/secrets.env"))

    def test_failure_is_logged_never_raised(self):
        for failing in ("exit", "oserror"):
            oscompat._USER.clear()
            calls, run = self._run(returncode=5)
            side = run if failing == "exit" else OSError("no icacls")
            err = io.StringIO()
            with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                    mock.patch.dict(os.environ, {"USERPROFILE": "/nonexistent-profile"}), \
                    mock.patch("subprocess.run", side_effect=side), \
                    mock.patch.object(sys, "stderr", err):
                oscompat.make_private("/elsewhere/secrets.env")
            self.assertIn("could not make", err.getvalue(), failing)

    def test_user_from_the_environment_without_whoami(self):
        env = {"USERPROFILE": "/p", "USERNAME": "ann", "USERDOMAIN": "PC"}
        with mock.patch.dict(os.environ, env), \
                mock.patch("subprocess.run", side_effect=OSError("no whoami")):
            self.assertEqual(oscompat._current_user(), "PC\\ann")

    def test_secrets_and_state_writes_go_through_make_private(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(oscompat, "make_private") as mp:
            envfile.set_vars(os.path.join(d, "secrets.env"), {"A": "1"})
            p = persist.Persist(os.path.join(d, "s.state.json"))
            p.save_chat(1, ChatState(cwd=d))
        modes = [c.args[1] for c in mp.call_args_list]
        self.assertEqual(modes, [0o600, 0o600])


# -- F4: start.ps1 stop --------------------------------------------------------------------

class StopMarkerTests(unittest.TestCase):
    def setUp(self):
        self.sup = _load("supervise_t", "bin/supervise.py")

    def test_stopped_marker_keeps_the_task_from_restarting(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(self.sup, "log_dir", return_value=d):
            open(os.path.join(d, "stopped"), "w").close()
            ran = []
            self.assertEqual(self.sup.main([], run=lambda: ran.append(1) or 1), 0)
            self.assertEqual(ran, [])
            self.assertFalse(os.path.exists(os.path.join(d, "supervisor.pid")))
            # the console run (start.ps1 terminal) is an explicit start
            self.assertEqual(self.sup.main(["--once", "--console"], run=lambda: 3), 3)
            os.remove(os.path.join(d, "stopped"))
            self.assertEqual(self.sup.main(["--once"], run=lambda: 4), 4)


class PowerShellTextTests(unittest.TestCase):
    """The scripts cannot run here (CI parses them on Windows)."""

    def setUp(self):
        with open(os.path.join(ROOT, "start.ps1"), encoding="utf-8") as f:
            self.start = f.read()
        with open(os.path.join(ROOT, "install.ps1"), encoding="utf-8") as f:
            self.install = f.read()

    def _body(self, name):
        i = self.start.index(f"function {name}")
        return self.start[i:self.start.index("\n}\n", i)]

    def test_pid_is_checked_to_be_our_supervisor(self):
        body = self._body("Get-SupervisorPid")
        self.assertIn("Test-OurSupervisor", body)
        check = self._body("Test-OurSupervisor")
        self.assertIn("Win32_Process", check)
        self.assertIn("CommandLine", check)
        self.assertIn("$Supervisor", check)

    def test_stop_marks_before_killing_and_start_clears(self):
        stop = self._body("Stop-Bot")
        self.assertLess(stop.index("$StopFile"), stop.index("taskkill"))
        self.assertLess(stop.index("Get-SupervisorPid"), stop.index("taskkill"))
        start = self._body("Start-Bot")
        self.assertIn("Remove-Item -LiteralPath $StopFile", start)
        self.assertIn('Join-Path $Logs "stopped"', self.start)

    def test_stop_leaves_the_agents_running(self):
        # owner decision: agents keep running after the bot stops or restarts, on every OS
        stop = self._body("Stop-Bot")
        code = "\n".join(l for l in stop.splitlines() if not l.strip().startswith("#"))
        self.assertNotIn("/T", code)                      # never the whole tree
        self.assertIn("& taskkill.exe /PID $id /F", code)  # the verified supervisor
        self.assertIn("foreach ($b in $bots) { & taskkill.exe /PID $b /F", code)
        # the bot is found through its parent before the supervisor is gone
        self.assertLess(code.index("$bots = Get-BotPids $id"), code.index("taskkill"))
        bots = self._body("Get-BotPids")
        self.assertIn('Join-Path $Root "bin\\bot.py"', bots)
        self.assertIn("ParentProcessId", bots)
        self.assertIn("CommandLine", bots)
        # Stop-ScheduledTask would end every process the login task started
        script = "\n".join(l for l in self.start.splitlines() if not l.strip().startswith("#"))
        self.assertNotIn("Stop-ScheduledTask", script)

    def test_start_prefers_the_login_task(self):
        start = self._body("Start-Bot")
        self.assertLess(start.index("Start-ScheduledTask"), start.index("Start-Process"))

    def test_installer_warns_outside_the_profile_and_restarts(self):
        self.assertIn("outside your user folder", self.install)
        self.assertIn("start.ps1\") restart", self.install)


if __name__ == "__main__":
    unittest.main()
