#!/usr/bin/env python3
"""CLI of agentbot/crashguard.py for start.sh, the systemd unit and launchd (see there).

If agentbot itself cannot be loaded (a broken update), a small fallback here still ends a
crash loop: 8 starts within 30 minutes and it stays stopped; it never blocks a start
otherwise."""

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FALLBACK = os.path.join(ROOT, "logs", "crash-fallback.json")
FALLBACK_STARTS, FALLBACK_WINDOW = 8, 1800


def fallback(argv):
    cmd = argv[0] if argv else ""
    if cmd == "clear":
        try:
            os.remove(FALLBACK)
        except OSError:
            pass
        return 0
    if cmd not in ("before-start", "exec-bot"):
        return 3 if cmd == "config-changed" else 0
    now = time.time()
    try:
        with open(FALLBACK, encoding="utf-8") as f:
            starts = [t for t in json.load(f) if now - float(t) < FALLBACK_WINDOW]
    except (OSError, ValueError, TypeError):
        starts = []
    if len(starts) >= FALLBACK_STARTS:
        print("[error] kickagents stopped: it cannot load its own code (a broken update?). "
              "Install it again; then start it.", file=sys.stderr, flush=True)
        return 0 if cmd == "exec-bot" else 3
    try:
        os.makedirs(os.path.dirname(FALLBACK), exist_ok=True)
        with open(FALLBACK, "w", encoding="utf-8") as f:
            json.dump(starts + [now], f)
    except OSError:
        pass
    if cmd == "exec-bot":
        os.execvp(argv[1], argv[1:])
    return 0


def main():
    sys.path.insert(0, ROOT)
    try:
        from agentbot import crashguard
    except Exception as e:  # noqa: BLE001 - a broken install must still run (or stop) the bot
        print(f"[warn] crashguard unavailable ({type(e).__name__}: {e}), using the fallback",
              file=sys.stderr, flush=True)
        return fallback(sys.argv[1:])
    if sys.argv[1:2] == ["ping"]:
        return 0
    return crashguard.main()


if __name__ == "__main__":
    sys.exit(main())
