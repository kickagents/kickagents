#!/usr/bin/env python3
"""The fake Bot API as a long-running server, plus a control port, for the service tier.

Inside a VM or container the bot runs under the real service manager (systemd, launchd,
Task Scheduler) and talks to this server instead of Telegram. The test scripts drive it
through the control port with the `ctl` subcommands (stdlib only, no curl needed):

    fake_bot_api.py serve --port 18081 --ctl-port 18082
    fake_bot_api.py ctl push USER TEXT          a user message
    fake_bot_api.py ctl click USER PREFIX       press the newest button whose data starts so
    fake_bot_api.py ctl wait USER NEEDLE [SEC]  exit 0 once NEEDLE is in the chat, else 1
    fake_bot_api.py ctl button USER LABEL       exit 0 once a button label starts with LABEL
    fake_bot_api.py ctl polls                   how many getUpdates calls so far
    fake_bot_api.py ctl text USER               the chat as the user sees it

Never binds anything but 127.0.0.1.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "integration"))
from fake_telegram import FakeTelegram  # noqa: E402

TOKEN = "4242:SERVICE-TIER-FAKE-TOKEN"


def has_button(fake, user, text):
    """True when a message in the chat shows a button whose label starts with `text`."""
    return any(b.get("text", "").startswith(text) for m in fake.chat_messages(user)
               for row in (m.get("markup") or {}).get("inline_keyboard", []) for b in row)


def serve(port: int, ctl_port: int, token: str, state: str) -> None:
    fake = FakeTelegram(token, port=port).start()
    # like Telegram, update ids keep counting across a restart of this server (a reboot of
    # the test machine): the bot remembers the last one it handled
    try:
        with open(state, encoding="utf-8") as f:
            fake.next_update_id = int(json.load(f)["next_update_id"])
    except (OSError, ValueError, KeyError):
        pass

    def save():
        if state:
            os.makedirs(os.path.dirname(state) or ".", exist_ok=True)
            with open(state, "w", encoding="utf-8") as f:
                json.dump({"next_update_id": fake.next_update_id}, f)

    class Ctl(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, status, payload):
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/polls":
                return self.reply(200, {"polls": len(fake.calls_of("getUpdates"))})
            if self.path.startswith("/text/"):
                return self.reply(200, {"text": fake.chat_text(int(self.path[6:]))})
            self.reply(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            user = int(body.get("user", 0))
            timeout = float(body.get("timeout", 15))
            try:
                if self.path == "/push":
                    fake.push_text(user, body["text"])
                    save()
                elif self.path == "/click":
                    mid, data = fake.wait_for(lambda: fake.find_button(user, body["prefix"]),
                                              timeout, f"button {body['prefix']}")
                    fake.push_callback(user, data, mid)
                    save()
                elif self.path == "/wait":
                    fake.wait_text(user, body["needle"], timeout)
                elif self.path == "/button":
                    fake.wait_for(lambda: has_button(fake, user, body["text"]), timeout,
                                  f"a button {body['text']!r}")
                else:
                    return self.reply(404, {})
            except AssertionError as e:
                return self.reply(408, {"error": str(e)[-2000:]})
            self.reply(200, {"ok": True})

    ctl = ThreadingHTTPServer(("127.0.0.1", ctl_port), Ctl)
    ctl.daemon_threads = True
    threading.Thread(target=ctl.serve_forever, daemon=True).start()
    print(f"fake Bot API on 127.0.0.1:{port}, control on 127.0.0.1:{ctl_port}", flush=True)
    while True:
        time.sleep(3600)


def ctl(port: int, args: list[str]) -> int:
    base = f"http://127.0.0.1:{port}"

    def post(path, payload, timeout):
        req = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout + 10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    cmd, out = args[0], {}
    if cmd == "polls":
        with urllib.request.urlopen(base + "/polls", timeout=10) as r:
            print(json.load(r)["polls"])
        return 0
    if cmd == "text":
        with urllib.request.urlopen(f"{base}/text/{int(args[1])}", timeout=10) as r:
            print(json.load(r)["text"])
        return 0
    if cmd == "push":
        status, _ = post("/push", {"user": int(args[1]), "text": args[2]}, 5)
    elif cmd == "click":
        status, out = post("/click", {"user": int(args[1]), "prefix": args[2], "timeout": 20}, 20)
    elif cmd == "button":
        status, out = post("/button", {"user": int(args[1]), "text": args[2], "timeout": 30}, 30)
    elif cmd == "wait":
        timeout = float(args[3]) if len(args) > 3 else 30.0
        status, out = post("/wait", {"user": int(args[1]), "needle": args[2],
                                     "timeout": timeout}, timeout)
    else:
        print(f"unknown ctl command {cmd}", file=sys.stderr)
        return 2
    if status != 200:
        print(f"ctl {cmd} failed: {out.get('error', status)}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("serve", "ctl"))
    ap.add_argument("--port", type=int, default=18081)
    ap.add_argument("--ctl-port", type=int, default=18082)
    ap.add_argument("--token", default=TOKEN)
    ap.add_argument("--state", default="", help="file that keeps update ids across restarts")
    ap.add_argument("args", nargs="*")
    a = ap.parse_args()
    if a.mode == "serve":
        serve(a.port, a.ctl_port, a.token, a.state)
        return 0
    return ctl(a.ctl_port, a.args)


if __name__ == "__main__":
    sys.exit(main())
