"""CORE-E2E-27: the line to Telegram is cut mid-stream and comes back.

A stdlib TCP proxy (netproxy.CutProxy) sits between the bot and the fake Bot API and drops
every connection while the agent works. The bot reconnects, delivers the answer once, and
no card keeps a dead Stop button (closing edits that failed are tried again at the end).
"""

import json
import os
import shutil
import tempfile

from .harness import BotTestCase
from .netproxy import CutProxy


class ConnectionCut(BotTestCase):
    @classmethod
    def prepare(cls, bot):
        cls.gates = tempfile.mkdtemp(prefix="kickagents-gate-")
        bot.env["FAKE_AGENT_GATE"] = os.path.join(cls.gates, "open")
        cls.proxy = CutProxy(bot.tg.server.server_address[1]).start()
        bot.env["TG_AGENT_API_BASE"] = cls.proxy.base

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.proxy.stop()
        shutil.rmtree(cls.gates, ignore_errors=True)

    def card_known(self):
        """The id of the live card once the bot has it (the restart journal holds it):
        cutting before that would lose the sendMessage answer itself, and a message the
        bot never heard of cannot be closed by anyone."""
        try:
            with open(self.bot.env["TG_AGENT_LOG"] + ".state.json", encoding="utf-8") as f:
                entry = json.load(f).get("inflight", {}).get(str(self.uid)) or {}
        except (OSError, ValueError):
            return None
        return entry.get("card")

    def test_line_cut_mid_stream_then_back_answer_once(self):
        """CORE-E2E-27: the cut comes while the agent's first words wait to be written into
        the card (they go out 3 s after the agent spoke), so that edit fails; afterwards
        the answer arrives once and no card keeps a dead Stop button."""
        self.activate("claude")
        done = self.finished_prompts()
        self.say("[[scenario:gate]] u-cut")
        card = self.tg.wait_for(self.card_known, 10, "the bot to know its live card")
        self.proxy.cut()
        self.assertTrue(self.proxy.wait_refused(3), "the bot never tried to reconnect")
        self.proxy.restore()
        with open(self.bot.env["FAKE_AGENT_GATE"], "w", encoding="utf-8"):
            pass
        self.expect("gate passed: [[scenario:gate]] u-cut", timeout=30)
        self.tg.wait_for(lambda: self.finished_prompts() > done, 30, "the cut run to end")
        self.ask("u-after cut", "echo: u-after cut", timeout=30)
        answers = [m for m in self.tg.chat_messages(self.uid) if "gate passed" in m["text"]]
        self.assertEqual(len(answers), 1, self.text())
        self.assertEqual(self.text().count("waiting at the gate"), 1, self.text())
        self.assertFalse(self.tg.find_button(self.uid, "r:stop:"),
                         f"a dead Stop button (the first card was {card})")
