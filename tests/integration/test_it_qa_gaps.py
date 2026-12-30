"""Release QA, phase 1: user-visible behaviour that had unit tests only, now through the real
bot process and the strict fake Bot API.

    QA-CORE-01  the free edition's command menu has no Pro commands
    QA-CORE-02  a button tapped twice acts once
    QA-CORE-03  /setup while a task runs asks first and leaves the task running
    QA-CORE-04  another copy of the bot on the same token: the owner is told once
"""

import json
import time
import unittest

from integration.harness import BotTestCase

PRO_COMMANDS = {"model", "resume", "ls", "cd", "cat", "bg", "continue", "login", "limits", "usage"}


class FreeEditionSurface(BotTestCase):
    def test_free_menu_has_no_pro_commands(self):
        """QA-CORE-01"""
        menus = self.tg.wait_for(lambda: self.tg.calls_of("setMyCommands"), 15, "setMyCommands")
        for call in menus:
            names = {c["command"] for c in json.loads(call["params"]["commands"])}
            self.assertTrue({"start", "help", "cancel"} & names, names)
            self.assertEqual(names & PRO_COMMANDS, set(), f"Pro commands in the free menu: {names}")

    def test_a_button_tapped_twice_acts_once(self):
        """QA-CORE-02"""
        self.say("/claude")
        self.expect("🤖 Agent:")
        mid, data = self.tg.wait_for(lambda: self.tg.find_button(self.uid, "h:new"), 10, "h:new")
        self.tg.push_callback(self.uid, data, mid)
        self.tg.push_callback(self.uid, data, mid)
        self.expect("New session")
        # the second tap may only be answered; nothing a fixed window could miss is sent twice
        time.sleep(1.5)
        self.assertEqual(self.text().count("New session"), 1, self.text())

    def test_setup_while_a_task_runs_asks_and_keeps_the_task(self):
        """QA-CORE-03"""
        self.activate()
        before = len(self.bot.agent_calls())
        self.say("[[scenario:slow]] take your time")
        self.tg.wait_for(lambda: len(self.bot.agent_calls()) > before, 15, "the agent started")
        self.say("/setup")
        self.expect("still running")
        self.assertNotIn("1/4", self.text())          # the wizard did not start
        self.say("/cancel")
        self.expect("Stopped", timeout=15)


class SecondCopy(BotTestCase):
    def test_another_copy_on_the_same_token_is_reported_once(self):
        """QA-CORE-04: Telegram answers 409 while another copy polls. The bot waits 10-30 s
        after each 409 (copies must not poll in lockstep), so two 409s take up to a minute."""
        self.tg.fail_next["getUpdates"] = [409] * 2
        notice = "Another copy of this bot is running"
        uid = self.bot.env["TG_ALLOWED_USER_IDS"].split(",")[0]
        self.tg.wait_text(int(uid), notice, timeout=20)
        self.tg.wait_for(lambda: not self.tg.fail_next.get("getUpdates"), 75, "the 409s served")
        self.assertEqual(self.tg.chat_text(int(uid)).count(notice), 1)
        self.say("/help")                              # polling works again afterwards
        self.expect("/new", timeout=45)


if __name__ == "__main__":
    unittest.main()
