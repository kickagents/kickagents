"""Stop kills the agent and every command it started, including a background command in a
process group of its own (Claude's run_in_background): the live E2E left `sleep 60`
running after Stop."""

import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, oscompat  # noqa: E402

# the "agent": starts a background command in a NEW session (own group), prints its pid,
# then waits like an agent that is still working
AGENT = (
    "import subprocess, sys, time\n"
    "bg = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
    " start_new_session=True)\n"
    "print(bg.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill(0): ask ps for its state
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                         text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


@unittest.skipIf(os.name == "nt", "process groups; Windows Stop is in test_oscompat")
class KillTreeTests(unittest.TestCase):
    def test_background_command_in_its_own_group_is_stopped_too(self):
        p = subprocess.Popen([sys.executable, "-c", AGENT], stdout=subprocess.PIPE,
                             text=True, start_new_session=True)
        try:
            bg = int(p.stdout.readline())
            self.assertNotEqual(os.getpgid(bg), os.getpgid(p.pid))   # really another group
            agent.kill_tree(p.pid)
            p.wait(5)
            deadline = time.monotonic() + 5
            while alive(bg) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(alive(bg), "the background command survived Stop")
        finally:
            p.stdout.close()
            if p.poll() is None:
                p.kill()
                p.wait()

    def test_never_signals_the_bots_own_group(self):
        agent.kill_tree(os.getpid() + 10_000_000)          # no such process: no error
        self.assertTrue(alive(os.getpid()))


# Windows: waits for "go" (so it is in the run's job first), starts a child, prints its pid
WIN_AGENT = (
    "import subprocess, sys, time\n"
    "sys.stdin.readline()\n"
    "bg = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(bg.pid, flush=True)\n"
    "time.sleep(60)\n"
)


@unittest.skipUnless(os.name == "nt", "the real Windows Job Object")
class WindowsJobTests(unittest.TestCase):
    def start(self):
        p = subprocess.Popen([sys.executable, "-c", WIN_AGENT], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, **oscompat.popen_kwargs())
        self.addCleanup(self.cleanup, p)
        oscompat.track(p)
        self.assertIn(p.pid, oscompat._JOBS)
        p.stdin.write("go\n")
        p.stdin.flush()
        return p, int(p.stdout.readline())

    def cleanup(self, p):
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        oscompat._close_job(p.pid, terminate=True)
        for f in (p.stdin, p.stdout):
            f.close()
        p.wait(10)

    def wait_dead(self, pid, timeout=10):
        deadline = time.monotonic() + timeout
        while oscompat.pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        return oscompat.pid_alive(pid) is False

    def test_stop_ends_the_agent_and_its_child(self):
        p, child = self.start()
        agent.kill_tree(p.pid)
        p.wait(10)
        self.assertTrue(self.wait_dead(child), "the agent's child survived Stop")

    def test_closing_the_job_leaves_the_agent_running(self):
        # what happens to the handle when the bot exits or crashes: no kill on close
        p, child = self.start()
        self.assertTrue(oscompat._close_job(p.pid))
        time.sleep(0.5)
        self.assertIsNone(p.poll(), "the agent was ended with its job handle")
        self.assertTrue(oscompat.pid_alive(child))
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        self.assertTrue(self.wait_dead(child), "taskkill /T still ends the whole tree")


if __name__ == "__main__":
    unittest.main()
