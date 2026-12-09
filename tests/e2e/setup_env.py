#!/usr/bin/env python3
"""One-time setup of the real-Telegram E2E tier (Telegram test environment).

Signs in a test account and asks the test-environment @BotFather for a bot. Saves the
Telethon session string and the bot token to ~/.kickagents-e2e/config.json (0600).
Needs Telethon (dev-only venv, see README.md) and KICKAGENTS_E2E_API_ID / _API_HASH.
"""

import json
import os
import random
import re
import sys
import time

from telethon.sessions import StringSession
from telethon.sync import TelegramClient

TEST_DC = {1: "149.154.175.10", 2: "149.154.167.40", 3: "149.154.175.117"}
CONFIG = os.path.expanduser("~/.kickagents-e2e/config.json")


def test_client(api_id, api_hash, session="", dc=2):
    client = TelegramClient(StringSession(session), api_id, api_hash)
    client.session.set_dc(dc, TEST_DC[dc], 443)
    return client


def main():
    api_id = int(os.environ["KICKAGENTS_E2E_API_ID"])
    api_hash = os.environ["KICKAGENTS_E2E_API_HASH"]
    dc = 2
    phone = os.environ.get("KICKAGENTS_E2E_PHONE") or f"99966{dc}{random.randint(0, 9999):04d}"
    client = test_client(api_id, api_hash, dc=dc)
    client.start(phone=phone, code_callback=lambda: str(dc) * 5,
                 first_name="kickagents", last_name="e2e")
    me = client.get_me()
    username = f"kick_e2e_{int(time.time()) % 10**8}_bot"
    with client.conversation("BotFather", timeout=60) as conv:
        conv.send_message("/newbot")
        conv.get_response()
        conv.send_message("kickagents e2e")
        conv.get_response()
        conv.send_message(username)
        reply = conv.get_response().raw_text
    m = re.search(r"(\d+:[A-Za-z0-9_-]{30,})", reply)
    if not m:
        sys.exit("BotFather did not return a token:\n" + reply[:500])
    os.makedirs(os.path.dirname(CONFIG), mode=0o700, exist_ok=True)
    data = {"api_id": api_id, "api_hash": api_hash, "dc": dc, "phone": phone,
            "user_id": me.id, "session": client.session.save(),
            "bot_token": m.group(1), "bot_username": username}
    fd = os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    print(f"Saved test account {me.id} and bot @{username} to {CONFIG}")
    client.disconnect()


if __name__ == "__main__":
    main()
