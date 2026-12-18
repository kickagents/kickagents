"""Small safety properties: private state file, pruned uploads, a failing footer."""

import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, backends, intake  # noqa: E402
from agentbot.persist import Persist  # noqa: E402
from agentbot.state import ChatState  # noqa: E402
from test_e2e import CLAUDE_STREAM, FakePopen, FakeTelegram, cfg  # noqa: E402


class HardeningTests(unittest.TestCase):
    def test_state_file_is_private(self):
        with tempfile.TemporaryDirectory() as d:
            p = Persist(os.path.join(d, "x.state.json"))
            p.save_chat(1, ChatState(cwd=d))
            mode = stat.S_IMODE(os.stat(p.path).st_mode)
            if os.name != "nt":  # Windows: no Unix modes
                self.assertEqual(mode, 0o600)

    def test_old_uploads_are_pruned(self):
        with tempfile.TemporaryDirectory() as d:
            old, new = os.path.join(d, "old.txt"), os.path.join(d, "new.txt")
            for path in (old, new):
                with open(path, "w") as f:
                    f.write("x")
            past = time.time() - (intake.UPLOAD_KEEP_DAYS + 1) * 86400
            os.utime(old, (past, past))
            intake._prune_uploads(d)
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(new))

    def test_failing_footer_keeps_the_answer(self):
        tg = FakeTelegram()
        b = backends.get("claude")
        with mock.patch.object(agent.subprocess, "Popen", lambda *a, **k: FakePopen(list(CLAUDE_STREAM))), \
             mock.patch.object(agent.Runner, "footer_lines", side_effect=RuntimeError("boom")):
            session, err = agent.run_stream(tg, cfg(), b, "do it", "/repo", None, 1, ChatState(cwd="/repo"))
        self.assertIsNone(err)
        self.assertIn("Done.", "\n".join(tg.sent))

    def test_stderr_buffer_is_bounded(self):
        r = agent.Runner(FakeTelegram(), cfg(), backends.get("claude"), "p", "/tmp", None, 1, ChatState(cwd="/tmp"))
        r.err_lines.extend(f"line {i}\n" for i in range(10000))
        self.assertLessEqual(len(r.err_lines), 400)


if __name__ == "__main__":
    unittest.main()
