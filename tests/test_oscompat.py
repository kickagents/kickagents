"""agentbot/oscompat.py: the Windows branches, checked on any system by switching IS_WINDOWS
(the real Windows run is the CI job on windows-latest)."""

import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import oscompat

SHIM = ('@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\n'
        'SETLOCAL\r\nCALL :find_dp0\r\n\r\nIF EXIST "%dp0%\\node.exe" (\r\n'
        '  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n  SET "_prog=node"\r\n'
        '  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\nendLocal & goto #_undefined_# 2>NUL || '
        'title %COMSPEC% & "%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n')


class WindowsArgvTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def _file(self, rel, text=""):
        path = os.path.join(self.dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_unix_argv_is_unchanged(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertEqual(oscompat.resolve_argv(["claude", "-p", "a & b"]),
                             ["claude", "-p", "a & b"])

    def test_npm_shim_runs_node_directly(self):
        # a .cmd goes through cmd.exe, where `& del x` in a task text would run
        shim = self._file("codex.cmd", SHIM)
        script = self._file("node_modules/@openai/codex/bin/codex.js", "")
        node = self._file("node.exe", "")
        task = 'fix it & del /q * | echo %PATH% "quoted"'
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("shutil.which", return_value=shim):
            argv = oscompat.resolve_argv(["codex", "exec", task])
        self.assertEqual(argv, [node, os.path.normpath(script), "exec", task])

    def test_node_from_path_when_not_next_to_the_shim(self):
        shim = self._file("codex.cmd", SHIM)
        self._file("node_modules/@openai/codex/bin/codex.js", "")
        which = {"codex": shim, "node": r"C:\nodejs\node.exe"}
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("shutil.which", side_effect=lambda n: which.get(n)):
            argv = oscompat.resolve_argv(["codex", "x"])
        self.assertEqual(argv[0], r"C:\nodejs\node.exe")

    def test_other_batch_files_are_refused(self):
        bat = self._file("agent.bat", "@echo off\r\nsomething.exe %*\r\n")
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("shutil.which", return_value=bat):
            with self.assertRaises(ValueError):
                oscompat.resolve_argv(["agent", "task"])

    def test_python_script_runs_with_this_python(self):
        script = self._file("fake_agent.py", "")
        with mock.patch.object(oscompat, "IS_WINDOWS", True):
            self.assertEqual(oscompat.resolve_argv([script, "-p"]), [sys.executable, script, "-p"])

    def test_cursor_launcher_runs_the_newest_version_with_node(self):
        # Cursor's .cmd runs PowerShell; the bot starts node.exe + index.js itself
        cmd = self._file("cursor-agent/cursor-agent.cmd", "@echo off\r\npowershell ...\r\n")
        self._file("cursor-agent/cursor-agent.ps1", "")
        for ver in ("2026.12.9-aaa111", "2026.12.15-bbb222", "2026.12.15-10-20-30-ccc333"):
            self._file(f"cursor-agent/versions/{ver}/node.exe", "")
            self._file(f"cursor-agent/versions/{ver}/index.js", "")
        self._file("cursor-agent/versions/promote-staged.cmd", "")
        newest = os.path.join(self.dir, "cursor-agent", "versions", "2026.12.15-10-20-30-ccc333")
        task = 'fix it & del /q *'
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("shutil.which", return_value=cmd):
            argv = oscompat.resolve_argv([cmd, "acp", task])
        self.assertEqual(argv, [os.path.join(newest, "node.exe"),
                                os.path.join(newest, "index.js"), "acp", task])

    def test_cursor_launcher_without_versions_is_refused(self):
        cmd = self._file("cursor-agent/agent.cmd", "@echo off\r\n")
        self._file("cursor-agent/cursor-agent.ps1", "")
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("shutil.which", return_value=cmd):
            with self.assertRaises(ValueError):
                oscompat.resolve_argv([cmd, "acp"])

    def test_exe_is_found_with_pathext(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("shutil.which", return_value=r"C:\Users\me\.local\bin\claude.exe"):
            self.assertEqual(oscompat.resolve_argv(["claude", "-p", "hi"]),
                             [r"C:\Users\me\.local\bin\claude.exe", "-p", "hi"])


class WindowsProcessTests(unittest.TestCase):
    def test_popen_flags(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", True):
            kw = oscompat.popen_kwargs()
        self.assertEqual(kw, {"creationflags": 0x00000200 | 0x08000000})
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertEqual(oscompat.popen_kwargs(), {"start_new_session": True})

    def test_stop_ends_the_whole_tree_with_taskkill(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("subprocess.run") as run:
            oscompat.kill_tree(4242)
            oscompat.kill_group(4243)
        argvs = [c.args[0] for c in run.call_args_list]
        self.assertEqual(argvs, [["taskkill", "/PID", "4242", "/T", "/F"],
                                 ["taskkill", "/PID", "4243", "/T", "/F"]])

    def test_stop_ends_the_job_first(self):
        closed = []
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.object(oscompat, "_close_job",
                                  side_effect=lambda pid, terminate=False: closed.append(pid) or True), \
                mock.patch("subprocess.run") as run:
            oscompat.kill_tree(77)
        self.assertEqual(closed, [77])
        run.assert_not_called()                        # taskkill only without a job

    def test_agent_jobs_have_no_kill_on_close(self):
        # owner decision: a bot crash or restart leaves the agents running on every OS, so
        # the run's job only groups the processes for Stop: no limits are set on it
        k = mock.Mock()
        k.CreateJobObjectW.return_value = 1234
        with mock.patch.object(oscompat, "_kernel32", return_value=k):
            self.assertEqual(oscompat._new_job(), 1234)
        k.SetInformationJobObject.assert_not_called()
        self.assertFalse(hasattr(oscompat, "_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE"))

    def test_finished_runs_close_their_job_without_ending_anything(self):
        k = mock.Mock()
        done = mock.Mock(pid=11)
        done.poll.return_value = 0
        oscompat._JOBS[11] = (done, 99)
        self.addCleanup(oscompat._JOBS.clear)
        new = mock.Mock(pid=12, _handle=5)
        k.CreateJobObjectW.return_value = 100
        k.AssignProcessToJobObject.return_value = 1
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.object(oscompat, "_kernel32", return_value=k), \
                _fake_wintypes():
            oscompat.track(new)
        k.TerminateJobObject.assert_not_called()
        self.assertIn(mock.call.CloseHandle(99), k.mock_calls)
        self.assertEqual(list(oscompat._JOBS), [12])

    def test_stop_terminates_the_job_of_the_run(self):
        k = mock.Mock()
        oscompat._JOBS[21] = (mock.Mock(), 77)
        self.addCleanup(oscompat._JOBS.clear)
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.object(oscompat, "_kernel32", return_value=k), \
                _fake_wintypes(), \
                mock.patch("subprocess.run") as run:
            oscompat.kill_tree(21)
        k.TerminateJobObject.assert_called_once_with(77, 1)
        k.CloseHandle.assert_called_once_with(77)
        run.assert_not_called()

    def test_track_is_a_no_op_elsewhere(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertIsNone(oscompat.track(object()))

    def test_private_files_skip_chmod_on_windows(self):
        # chmod only sets read-only there; outside the profile an ACL is set instead
        # (tests/test_windows_hardening.py)
        with mock.patch.object(oscompat, "IS_WINDOWS", True), mock.patch("os.chmod") as chmod, \
                mock.patch.object(oscompat, "_private_acl") as acl, \
                mock.patch.dict(os.environ, {"USERPROFILE": os.path.abspath(".")}):
            oscompat.make_private("x")
        chmod.assert_not_called()
        acl.assert_not_called()


class ChannelTests(unittest.TestCase):
    def _roundtrip(self, windows):
        d = tempfile.mkdtemp()
        with mock.patch.object(oscompat, "IS_WINDOWS", windows):
            server, address = oscompat.listen(os.path.join(d, "s.sock"))
        got = {}

        def serve():
            conn, _ = server.accept()
            with conn:
                got["data"] = conn.recv(100)
                conn.sendall(b"ok\n")

        t = threading.Thread(target=serve)
        t.start()
        with oscompat.connect(address, timeout=5) as s:
            s.sendall(b"hello")
            reply = s.recv(10)
        t.join(5)
        server.close()
        return address, got.get("data"), reply

    def test_windows_uses_loopback_tcp(self):
        address, data, reply = self._roundtrip(True)
        self.assertTrue(address.startswith("tcp:127.0.0.1:"), address)
        self.assertEqual((data, reply), (b"hello", b"ok\n"))

    @unittest.skipIf(os.name == "nt", "no Unix sockets on Windows")
    def test_unix_socket_elsewhere(self):
        address, data, reply = self._roundtrip(False)
        self.assertTrue(address.endswith("s.sock"))
        self.assertEqual((data, reply), (b"hello", b"ok\n"))


def _fake_wintypes():
    """ctypes.wintypes with HANDLE(h) == h, without importing the real one (it fails on
    Linux with Python 3.8)."""
    import contextlib
    import ctypes
    import types
    fake = types.SimpleNamespace(HANDLE=lambda h: h, DWORD=int)
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.dict(sys.modules, {"ctypes.wintypes": fake}))
    stack.enter_context(mock.patch.object(ctypes, "wintypes", fake, create=True))
    return stack


class PidAliveTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX branch")
    def test_posix(self):
        self.assertTrue(oscompat.pid_alive(os.getpid()))
        with mock.patch("os.kill", side_effect=ProcessLookupError):
            self.assertIs(oscompat.pid_alive(123), False)
        with mock.patch("os.kill", side_effect=PermissionError):
            self.assertIs(oscompat.pid_alive(123), True)
        with mock.patch("os.kill") as kill:
            oscompat.pid_alive(123)
        kill.assert_called_once_with(123, 0)         # signal 0: only asks

    def test_unknown_pids(self):
        for pid in (None, "", "abc", 0, -5):
            self.assertIsNone(oscompat.pid_alive(pid))

    def test_windows_never_uses_os_kill(self):
        # os.kill(pid, 0) on Windows would END the process
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch("os.kill") as kill, \
                mock.patch.object(oscompat, "_pid_alive_windows", return_value=False) as w:
            self.assertIs(oscompat.pid_alive(55), False)
        kill.assert_not_called()
        w.assert_called_once_with(55)

    def test_windows_query_failure_is_unknown(self):
        with mock.patch.object(oscompat, "_kernel32", side_effect=OSError("no kernel32")):
            self.assertIsNone(oscompat._pid_alive_windows(55))

    @unittest.skipUnless(os.name == "nt", "real Windows API")
    def test_windows_real(self):
        self.assertTrue(oscompat.pid_alive(os.getpid()))


POSIX = unittest.skipIf(os.name == "nt", "POSIX process groups")


class DescendantsTests(unittest.TestCase):
    def test_ps_failing_means_no_children(self):
        import subprocess
        for exc in (OSError("no ps"), subprocess.TimeoutExpired("ps", 5)):
            with mock.patch("subprocess.run", side_effect=exc):
                self.assertEqual(oscompat.descendants(1), [])

    def test_the_whole_tree_once_even_with_a_loop_and_noise(self):
        out = "  PID PPID\n 10 1\n 11 10\n garbage\n 12 11\n 10 12\n 20 2\n x 1\n"
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout=out)):
            self.assertEqual(oscompat.descendants(1), [10, 11, 12])
            self.assertEqual(oscompat.descendants(99), [])


@POSIX
class PosixSignalTests(unittest.TestCase):
    """kill_tree, kill_group, kill_session with the process calls replaced: who is signalled."""

    OWN = 100

    def patched(self, groups, killpg=None, kill=None):
        def getpgid(pid):
            g = groups.get(pid, ProcessLookupError)
            if isinstance(g, type) and issubclass(g, BaseException):
                raise g()
            return g
        self.killpg, self.kill = mock.Mock(side_effect=killpg), mock.Mock(side_effect=kill)
        import contextlib
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("os.getpgid", side_effect=getpgid))
        stack.enter_context(mock.patch("os.killpg", self.killpg))
        stack.enter_context(mock.patch("os.kill", self.kill))
        return stack

    def test_kill_tree_signals_every_group_but_the_bots(self):
        groups = {0: self.OWN, 5: 5, 6: self.OWN, 7: PermissionError, 8: 8}
        with mock.patch.object(oscompat, "descendants", return_value=[6, 7, 8]), \
                self.patched(groups, killpg=ProcessLookupError()):
            oscompat.kill_tree(5, oscompat.SIGTERM)
        self.assertEqual(sorted(c.args[0] for c in self.killpg.call_args_list), [5, 8])
        self.assertNotIn(self.OWN, [c.args[0] for c in self.killpg.call_args_list])
        self.kill.assert_called_once_with(6, oscompat.SIGTERM)     # the child in our group alone

    def test_kill_tree_of_a_process_already_gone(self):
        with mock.patch.object(oscompat, "descendants", return_value=[]), \
                self.patched({0: self.OWN}):
            oscompat.kill_tree(5)
        self.killpg.assert_not_called()
        self.kill.assert_not_called()

    def test_a_child_that_vanishes_mid_stop_is_skipped(self):
        calls = {"n": 0}

        def flaky(pid):
            calls["n"] += 1
            if pid == 6 and calls["n"] > 3:
                raise ProcessLookupError()
            return {0: self.OWN, 5: 5, 6: self.OWN}[pid]
        with mock.patch.object(oscompat, "descendants", return_value=[6]), \
                mock.patch("os.getpgid", side_effect=flaky), mock.patch("os.killpg"), \
                mock.patch("os.kill") as kill:
            oscompat.kill_tree(5)
        kill.assert_not_called()

    def test_kill_group(self):
        with self.patched({9: 90}):
            oscompat.kill_group(9)
        self.killpg.assert_called_once_with(90, oscompat.SIGTERM)
        with self.patched({}):
            oscompat.kill_group(9)                    # gone already: nothing raised
        self.killpg.assert_not_called()

    def test_kill_session_falls_back_to_the_process(self):
        with self.patched({}, killpg=OSError()):
            oscompat.kill_session(33)
        self.killpg.assert_called_once_with(33, oscompat.SIGKILL)
        self.kill.assert_called_once_with(33, oscompat.SIGKILL)
        with self.patched({}, killpg=OSError(), kill=OSError()):
            oscompat.kill_session(33)                 # both fail: still quiet

    def test_detach_session_when_already_a_leader(self):
        with mock.patch("os.setsid", side_effect=PermissionError()) as setsid:
            oscompat.detach_session()
        setsid.assert_called_once()

    def test_on_terminate_returns_the_old_handler(self):
        import signal
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        handler = mock.Mock()
        self.assertEqual(oscompat.on_terminate(handler), old)
        self.assertIs(signal.getsignal(signal.SIGTERM), handler)

    def test_pid_alive_unknown_on_other_errors(self):
        with mock.patch("os.kill", side_effect=OSError("EINVAL")):
            self.assertIsNone(oscompat.pid_alive(123))


class WindowsBranchTests(unittest.TestCase):
    """The Windows branches that need no real Windows API (switched with IS_WINDOWS)."""

    def setUp(self):
        p = mock.patch.object(oscompat, "IS_WINDOWS", True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(oscompat._JOBS.clear)

    def test_session_helpers_use_taskkill_or_nothing(self):
        with mock.patch("subprocess.run") as run, mock.patch("os.setsid", create=True) as setsid:
            oscompat.kill_session(5)
            oscompat.detach_session()
            self.assertIsNone(oscompat.on_terminate(mock.Mock()))
        self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "5", "/T", "/F"])
        setsid.assert_not_called()

    def test_a_failing_taskkill_is_quiet(self):
        import subprocess
        for exc in (OSError("no taskkill"), subprocess.TimeoutExpired("taskkill", 15)):
            with mock.patch("subprocess.run", side_effect=exc):
                oscompat.kill_tree(5)

    def test_a_job_that_cannot_take_the_process_is_closed(self):
        k = mock.Mock()
        k.CreateJobObjectW.return_value = 300
        k.AssignProcessToJobObject.return_value = 0
        with mock.patch.object(oscompat, "_kernel32", return_value=k), _fake_wintypes():
            oscompat.track(mock.Mock(pid=1, _handle=2))
        k.CloseHandle.assert_called_once_with(300)
        self.assertEqual(oscompat._JOBS, {})

    def test_no_job_or_a_failing_api_never_fails_the_run(self):
        k = mock.Mock()
        k.CreateJobObjectW.return_value = 0                   # no job
        with mock.patch.object(oscompat, "_kernel32", return_value=k), _fake_wintypes():
            oscompat.track(mock.Mock(pid=1, _handle=2))
        k.AssignProcessToJobObject.assert_not_called()
        with mock.patch.object(oscompat, "_kernel32", side_effect=OSError("no kernel32")), \
                _fake_wintypes():
            oscompat.track(mock.Mock(pid=1, _handle=2))
        self.assertEqual(oscompat._JOBS, {})

    def test_closing_an_unknown_or_broken_job(self):
        self.assertFalse(oscompat._close_job(404))
        oscompat._JOBS[5] = (mock.Mock(), 50)
        with mock.patch.object(oscompat, "_kernel32", side_effect=OSError("gone")), _fake_wintypes():
            self.assertFalse(oscompat._close_job(5, terminate=True))
        self.assertNotIn(5, oscompat._JOBS)
        with mock.patch.object(oscompat, "_close_job", return_value=False), \
                mock.patch("subprocess.run") as run:
            oscompat.kill_tree(5)                              # job lost: taskkill instead
        run.assert_called_once()

    def pid_alive(self, opened=7, last_error=0, got=1, code=259):
        import ctypes
        import types

        class DWORD:
            value = 0
        k = mock.Mock()
        k.OpenProcess.return_value = opened

        def get_exit(handle, ref):
            ref.value = code
            return got
        k.GetExitCodeProcess.side_effect = get_exit
        fake = types.SimpleNamespace(HANDLE=lambda h: h, DWORD=DWORD)
        with mock.patch.object(oscompat, "_kernel32", return_value=k), \
                mock.patch.dict(sys.modules, {"ctypes.wintypes": fake}), \
                mock.patch.object(ctypes, "wintypes", fake, create=True), \
                mock.patch.object(ctypes, "byref", side_effect=lambda x: x), \
                mock.patch.object(ctypes, "get_last_error", return_value=last_error, create=True):
            out = oscompat._pid_alive_windows(55)
        return out, k

    def test_pid_alive_windows_answers(self):
        out, k = self.pid_alive()
        self.assertIs(out, True)
        k.CloseHandle.assert_called_once_with(7)
        self.assertIs(self.pid_alive(code=0)[0], False)                    # exited
        self.assertIsNone(self.pid_alive(got=0)[0])                        # no answer
        self.assertIs(self.pid_alive(opened=0, last_error=87)[0], False)   # no such pid
        self.assertIsNone(self.pid_alive(opened=0, last_error=5)[0])       # access denied

    def test_profile_check_without_a_profile(self):
        with mock.patch.dict(os.environ, {"USERPROFILE": ""}):
            self.assertFalse(oscompat._in_profile("/x/secrets.env"))
        with mock.patch.dict(os.environ, {"USERPROFILE": "/p"}), \
                mock.patch("os.path.abspath", side_effect=ValueError("bad path")):
            self.assertFalse(oscompat._in_profile("/p/x"))

    def test_current_user_from_whoami_and_cached(self):
        oscompat._USER.clear()
        self.addCleanup(oscompat._USER.clear)
        out = '"pc\\ann","S-1-5-21-1-2-3-1001"\r\n'
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout=out)) as run:
            self.assertEqual(oscompat._current_user(), "*S-1-5-21-1-2-3-1001")
            self.assertEqual(oscompat._current_user(), "*S-1-5-21-1-2-3-1001")
        run.assert_called_once()

    def test_no_user_means_no_acl_and_a_note(self):
        oscompat._USER.clear()
        self.addCleanup(oscompat._USER.clear)
        err = mock.Mock()
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="")), \
                mock.patch.dict(os.environ, {"USERNAME": "", "USERPROFILE": "/nowhere"}), \
                mock.patch.object(sys, "stderr", err):
            self.assertFalse(oscompat._private_acl("/elsewhere/secrets.env"))
        self.assertIn("cannot tell the current user", err.write.call_args.args[0])
        self.assertEqual(oscompat._USER, [])                   # not cached: asked again next time
        err.write.side_effect = OSError("no stderr")
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="")), \
                mock.patch.dict(os.environ, {"USERNAME": ""}), mock.patch.object(sys, "stderr", err):
            self.assertFalse(oscompat._private_acl("/x"))     # even the note may fail

    def test_user_without_a_domain(self):
        oscompat._USER.clear()
        self.addCleanup(oscompat._USER.clear)
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="")), \
                mock.patch.dict(os.environ, {"USERNAME": "ann", "USERDOMAIN": ""}):
            self.assertEqual(oscompat._current_user(), "ann")


class FileHelperTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def _file(self, rel, text=""):
        path = os.path.join(self.dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_cursor_with_node_next_to_the_launcher(self):
        cmd = self._file("ca/agent.cmd")
        self._file("ca/cursor-agent.ps1")
        self._file("ca/node.exe")
        base = os.path.dirname(cmd)
        self.assertEqual(oscompat._cursor_launch(cmd),
                         [os.path.join(base, "node.exe"), os.path.join(base, "index.js")])

    def test_cursor_versions_without_node_are_not_used(self):
        cmd = self._file("ca/agent.cmd")
        self._file("ca/cursor-agent.ps1")
        self._file("ca/versions/2026.12.15-abc123/index.js")   # no node.exe
        self._file("ca/versions/latest/node.exe")              # not a version name
        self.assertIsNone(oscompat._cursor_launch(cmd))

    def test_an_unreadable_or_foreign_shim_is_no_script(self):
        self.assertIsNone(oscompat._shim_script(self.dir))     # a folder: cannot be read
        self.assertIsNone(oscompat._shim_script(os.path.join(self.dir, "missing.cmd")))
        shim = self._file("x.cmd", SHIM)                          # the script is not there
        self.assertIsNone(oscompat._shim_script(shim))

    def test_empty_argv_and_names_elsewhere(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", True):
            self.assertEqual(oscompat.resolve_argv([]), [])
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertEqual(oscompat.safe_filename("a\x00b"), "a_b")
            self.assertEqual(oscompat.cmdline_too_long(["x" * 40000]), 0)
        with mock.patch.object(oscompat, "IS_WINDOWS", True):
            self.assertEqual(oscompat.cmdline_too_long(["x" * 100]), 0)
            self.assertGreater(oscompat.cmdline_too_long(["x" * 40000]), oscompat.CMDLINE_LIMIT)

    def test_birth_time(self):
        import types
        self.assertEqual(oscompat.birth_time(types.SimpleNamespace(st_birthtime=12)), 12.0)
        self.assertIsNone(oscompat.birth_time(types.SimpleNamespace(st_birthtime=0)))
        self.assertIsNone(oscompat.birth_time(types.SimpleNamespace()))

    @POSIX
    def test_a_second_lock_on_the_same_file_is_refused(self):
        path = os.path.join(self.dir, "bot.lock")
        first = oscompat.lock_single(path)
        self.addCleanup(first.close)
        self.assertIsNotNone(first)
        self.assertIsNone(oscompat.lock_single(path))
        first.close()
        again = oscompat.lock_single(path)
        self.assertIsNotNone(again)
        again.close()


class EndWithThisProcessTests(unittest.TestCase):
    def test_nothing_to_do_outside_windows(self):
        with mock.patch.object(oscompat, "IS_WINDOWS", False):
            self.assertIsNone(oscompat.end_with_this_process(mock.Mock()))
            oscompat.close_handle(None)

    @unittest.skipUnless(os.name == "nt", "real Windows job objects")
    def test_taskkill_of_the_supervisor_ends_the_bot_but_not_its_agent(self):
        # supervisor -> bot (in the job) -> agent (silently leaves the job)
        import subprocess
        import time
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pids = os.path.join(d, "pids")
        bot = ("import subprocess, sys, time\n"
               "a = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
               f"open({pids!r} + '.agent', 'w').write(str(a.pid))\n"
               "time.sleep(60)\n")
        sup = ("import subprocess, sys, time\n"
               f"sys.path.insert(0, {root!r})\n"
               "from agentbot import oscompat\n"
               f"p = subprocess.Popen([sys.executable, '-c', {bot!r}])\n"
               "job = oscompat.end_with_this_process(p)\n"
               f"open({pids!r} + '.bot', 'w').write(str(p.pid) + ' ' + str(bool(job)))\n"
               "time.sleep(60)\n")
        s = subprocess.Popen([sys.executable, "-c", sup])
        self.addCleanup(lambda: s.poll() is None and s.kill())
        deadline = time.monotonic() + 30
        while not (os.path.exists(pids + ".bot") and os.path.exists(pids + ".agent")):
            self.assertLess(time.monotonic(), deadline, "the processes did not start")
            time.sleep(0.1)
        time.sleep(0.2)
        with open(pids + ".bot") as f:
            bot_pid, has_job = f.read().split()
        with open(pids + ".agent") as f:
            agent_pid = int(f.read())
        self.assertEqual(has_job, "True")
        subprocess.run(["taskkill", "/PID", str(s.pid), "/F"], capture_output=True)
        deadline = time.monotonic() + 10
        while oscompat.pid_alive(int(bot_pid)) and time.monotonic() < deadline:
            time.sleep(0.1)
        try:
            self.assertFalse(oscompat.pid_alive(int(bot_pid)), "the bot outlived its supervisor")
            self.assertTrue(oscompat.pid_alive(agent_pid), "the agent was ended with the bot")
        finally:
            subprocess.run(["taskkill", "/PID", str(agent_pid), "/F"], capture_output=True)


if __name__ == "__main__":
    unittest.main()
