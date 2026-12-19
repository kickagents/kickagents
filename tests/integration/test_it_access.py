"""Integration: who may talk to the bot, owner pairing, setup mode, restarts, Telegram
API failures and message batching - against the real bot process (no network, no tokens)."""

import json
import os
import time
import unittest

from .harness import BotProcess, BotTestCase

STRANGER = 777


class Access(BotTestCase):
    def test_strangers_and_groups_get_no_reply(self):
        self.say("hello", uid=STRANGER)
        self.tg.push_text(self.uid, "/start", chat_type="group")
        self.tg.push_callback(STRANGER, "bck:codex", 1, strict=False)
        self.say("/whoami")                         # a later message proves the bot is alive
        self.expect("chat_id")
        self.assertEqual(self.text(STRANGER), "")
        sent_to = {str(c["params"].get("chat_id")) for c in self.tg.calls_of("sendMessage")}
        self.assertNotIn(str(STRANGER), sent_to)
        self.assertFalse(self.calls("hello"))
        with open(self.bot.env["TG_AGENT_LOG"], encoding="utf-8") as f:
            denied = [json.loads(x) for x in f if '"denied"' in x]
        self.assertTrue(any(d.get("user_id") == STRANGER for d in denied))


class Pairing(unittest.TestCase):
    def setUp(self):
        self.bot = BotProcess({"TG_AGENT_SETUP_CODE": "pair-123456"}, allowed=[]).start()
        self.tg = self.bot.tg

    def tearDown(self):
        self.bot.close()

    def test_owner_pairs_with_the_code_and_then_only_the_owner_is_served(self):
        self.tg.push_text(2001, "/start")
        self.tg.wait_text(2001, "pairing code")
        self.tg.push_text(2001, "/start wrong")
        self.tg.wait_text(2001, "Wrong pairing code")
        self.tg.push_text(2001, "/start pair-123456")
        self.tg.wait_text(2001, "Paired")
        with open(self.bot.env["TG_AGENT_SECRETS_FILE"], encoding="utf-8") as f:
            saved = f.read()
        self.assertIn("TG_ALLOWED_USER_IDS=2001", saved.replace('"', "").replace("'", ""))
        self.assertNotIn("pair-123456", saved)       # one-time code is removed
        self.tg.push_text(2002, "/start pair-123456")  # a second person: ignored now
        self.tg.push_text(2001, "/whoami")
        self.tg.wait_text(2001, "chat_id")
        self.assertEqual(self.tg.chat_text(2002), "")

    def test_guessing_is_locked_after_five_wrong_codes(self):
        for i in range(5):
            self.tg.push_text(2003, f"guess-{i}")
        self.tg.wait_for(lambda: self.tg.chat_text(2003).count("Wrong pairing code") == 5, 10,
                         "five refusals")
        self.tg.push_text(2003, "pair-123456")
        time.sleep(1.0)
        self.assertNotIn("Paired", self.tg.chat_text(2003))


class NoOwnerNoCode(unittest.TestCase):
    def test_tells_the_user_their_id(self):
        bot = BotProcess(allowed=[]).start()
        try:
            bot.tg.push_text(2010, "hi")
            bot.tg.wait_text(2010, "Your user id: 2010")
        finally:
            bot.close()


class SetupMode(BotTestCase):
    PROJECTS = False                                  # no projects, no free navigation

    def test_prompts_wait_until_projects_are_chosen(self):
        self.say("please run")
        self.expect("setup")
        time.sleep(0.5)
        self.assertFalse(self.calls("please run"))


class Batching(BotTestCase):
    def test_album_is_one_turn_with_all_files(self):
        self.activate("claude")
        before = self.finished_prompts()
        self.tg.push_document(self.uid, "a.txt", b"A", caption="p-album compare", media_group_id="g1")
        self.tg.push_document(self.uid, "b.txt", b"B", media_group_id="g1")
        self.tg.wait_for(lambda: self.finished_prompts() > before, 15, "album turn")
        time.sleep(0.5)
        calls = self.calls("p-album")
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0]["prompt"].count("[Attached file saved at:"), 2)

    def test_long_message_split_by_telegram_is_joined(self):
        self.activate("claude")
        before = self.finished_prompts()
        self.say("p-split " + "a" * 3600)
        self.say("b" * 1200 + " tail-marker")
        self.tg.wait_for(lambda: self.finished_prompts() > before, 15, "joined turn")
        calls = self.calls("p-split")
        self.assertEqual(len(calls), 1)
        self.assertIn("tail-marker", calls[0]["prompt"])


class Resilience(BotTestCase):
    def test_restart_keeps_the_session(self):
        self.activate("claude")
        self.ask("p-before-restart", "echo: p-before-restart")
        sid = f"claude-sess-{self.calls('p-before-restart')[-1]['pid']}"
        self.bot.restart()
        self.ask("p-after-restart", "echo: p-after-restart")
        self.assertEqual(self.calls("p-after-restart")[-1]["session"], sid)

    def test_restart_mid_request_tells_the_user(self):
        self.activate("claude")
        self.say("[[scenario:slow]] p-interrupted")
        self.tg.wait_for(lambda: self.calls("p-interrupted"), 10, "slow agent start")
        self.tg.wait_for(lambda: self.tg.find_button(self.uid, "r:stop:"), 10, "the live card")
        self.bot.restart()
        self.expect("The bot restarted while Claude was working in proj")
        self.expect("The agent may still finish, but its answer will not come here.")
        # the old card's Stop button belonged to the dead bot process: it is gone
        self.assertFalse(self.tg.find_button(self.uid, "r:stop:"))

    def test_telegram_5xx_and_429_are_retried(self):
        self.activate("claude")
        self.tg.fail_next["sendMessage"] = [502, 429]
        self.ask("p-flaky", "echo: p-flaky", timeout=20)

    def test_getupdates_failure_recovers(self):
        self.activate("claude")
        self.tg.fail_next["getUpdates"] = [500]
        self.say("/whoami")
        self.expect("chat_id", timeout=15)


if __name__ == "__main__":
    unittest.main()
