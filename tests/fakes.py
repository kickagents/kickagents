"""A complete test double of the Telegram transport (agentbot.telegram.Transport).

Every method of the real transport exists here with the same keywords, so the core never
has to probe a transport. Test files subclass it and override what they record;
tests/test_fakes.py checks that it stays in step with `Transport`."""

from __future__ import annotations


class FakeTransport:
    def __init__(self):
        self.text_transforms = []
        self.sent_cards = []            # (chat_id, text, markup, silent)
        self.keyboards = []             # (chat_id, text, markup)
        self.calls = []                 # (method, params)

    def call(self, method, params, timeout=65):
        self.calls.append((method, params))
        return {"ok": True, "result": {}}

    def send(self, chat_id, text, silent=False, into=None):
        return False

    def send_markup(self, chat_id, text, markup, html=False):
        return None

    def send_card(self, chat_id, text, markup=None, html=False, silent=True):
        self.sent_cards.append((chat_id, text, markup, silent))
        return 1000 + len(self.sent_cards)

    def send_keyboard(self, chat_id, text, markup):
        self.keyboards.append((chat_id, text, markup))
        return True

    def send_document(self, chat_id, path, caption=""):
        return True

    def edit_message(self, chat_id, message_id, text, markup=None, html=False):
        return True

    def delete_message(self, chat_id, message_id):
        return True

    def answer_cbq(self, cbq_id, text=None):
        return None

    def set_menu(self, chat_id, commands):
        return None

    def backing_off(self):
        return False
