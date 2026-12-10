"""Stop kills the agent and every command it started, including a background command in a
process group of its own (Claude's run_in_background): the live E2E left `sleep 60`
running after Stop."""

import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
