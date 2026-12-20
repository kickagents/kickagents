"""agentbot/oscompat.py: the Windows branches, checked on any system by switching IS_WINDOWS
(the real Windows run is the CI job on windows-latest)."""

import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import oscompat  # noqa: E402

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


class PidAliveTests(unittest.TestCase):
    def test_this_process_is_alive_and_a_finished_one_is_not(self):
        import subprocess
        self.assertTrue(oscompat.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(oscompat.pid_alive(p.pid))

    @unittest.skipIf(os.name == "nt", "Windows asks OpenProcess, never os.kill")
    def test_unsure_means_alive(self):
        self.assertTrue(oscompat.pid_alive(0))
        with mock.patch.object(oscompat.os, "kill", side_effect=PermissionError):
            self.assertTrue(oscompat.pid_alive(12345))

    def test_windows_never_signals_the_process(self):
        # os.kill(pid, 0) ends a process on Windows; without kernel32 the answer is "alive"
        with mock.patch.object(oscompat, "IS_WINDOWS", True), \
                mock.patch.object(oscompat, "_kernel32", side_effect=OSError), \
                mock.patch.object(oscompat.os, "kill") as kill:
            self.assertTrue(oscompat.pid_alive(12345))
        kill.assert_not_called()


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


if __name__ == "__main__":
    unittest.main()
