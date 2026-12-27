"""CORE-E2E-21: no prompt runs twice after a crash.

Telegram learns that an update was handled only from the next getUpdates (its offset). The
bot is killed (SIGKILL) after it handled update N but before that poll reached Telegram, so
after the restart Telegram hands out N again. The fake holds that poll (`freeze_from_offset`)
the way a crash would cut it off.
"""

from .harness import BotTestCase


class OffsetReplay(BotTestCase):
    def test_a_handled_update_is_not_run_again_after_a_crash(self):
        """CORE-E2E-21."""
        self.activate("claude")
        # the getUpdates after the prompt's update (the one that would confirm it) never
        # reaches Telegram: the crash comes first
        self.tg.freeze_from_offset = self.tg.next_update_id + 1
        self.ask("u-replay me", "echo: u-replay me")
        self.tg.wait_for(lambda: self.tg.frozen_polls >= 1, 10, "the confirming poll")
        self.bot.crash()
        self.tg.freeze_from_offset = None
        self.bot.start()
        self.ask("u-after restart", "echo: u-after restart")
        self.assertEqual(len(self.calls("u-replay me")), 1, "the prompt ran twice")
        self.assertEqual(self.text().count("echo: u-replay me"), 1)
