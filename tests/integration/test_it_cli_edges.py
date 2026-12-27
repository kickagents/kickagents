"""CORE-E2E-23: odd endings of a Claude CLI run, through the real bot process.

The Claude CLI's headless mode reports a rate limit as `is_error: true` while `subtype` stays
"success"; SIGTERM ends a turn with exit 143 and no result event; background work can keep
the CLI waiting and print "Background tasks still running" before it exits 0. Each time the
owner gets a clear message, the card loses its Stop button and the session is kept.
"""

from .harness import BotTestCase


class EdgeStreams(BotTestCase):
    """CORE-E2E-23: odd endings of a Claude CLI run."""

    def live_stop_buttons(self):
        return self.tg.find_button(self.uid, "r:stop:")

    def session_after(self, part):
        return self.calls(part)[-1]["session"]

    def test_is_error_with_subtype_success_is_an_error(self):
        self.activate("claude")
        self.ask("u-warm", "echo: u-warm")
        sid = f"claude-sess-{self.calls('u-warm')[-1]['pid']}"
        self.ask("[[scenario:iserror]] u-limited", "Rate limit reached")
        self.expect("Usage limit reached")              # said in plain words, not a success
        self.assertFalse(self.live_stop_buttons(), "a Stop button is left on a finished run")
        self.ask("u-next", "echo: u-next")
        self.assertEqual(self.session_after("u-next"), sid, "the session was lost")

    def test_stream_without_a_result(self):
        self.activate("claude")
        self.ask("u-warm2", "echo: u-warm2")
        sid = f"claude-sess-{self.calls('u-warm2')[-1]['pid']}"
        self.ask("[[scenario:noresult]] u-noresult", "turn may be incomplete")
        self.assertIn("partial thoughts", self.text())
        self.assertFalse(self.live_stop_buttons())
        self.ask("u-next2", "echo: u-next2")
        self.assertEqual(self.session_after("u-next2"), sid)

    def test_exit_143_after_sigterm(self):
        self.activate("claude")
        self.ask("u-warm3", "echo: u-warm3")
        sid = f"claude-sess-{self.calls('u-warm3')[-1]['pid']}"
        self.ask("[[scenario:sigterm]] u-sigterm", "turn may be incomplete")
        self.assertIn("half of the answer", self.text())
        self.assertFalse(self.live_stop_buttons())
        self.ask("u-next3", "echo: u-next3")
        self.assertEqual(self.session_after("u-next3"), sid)

    def test_background_tasks_still_running_with_exit_0(self):
        self.activate("claude")
        self.ask("[[scenario:bgstill]] u-bg", "main work done: [[scenario:bgstill]] u-bg")
        self.assertNotIn("error", self.text().lower())
        self.assertNotIn("Background tasks still running", self.text())
        self.assertFalse(self.live_stop_buttons())
