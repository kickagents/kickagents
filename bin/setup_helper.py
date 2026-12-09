#!/usr/bin/env python3
"""Small helpers for install.sh (standard library only).

  setup_helper.py get NAME                  print a value from secrets.env
  setup_helper.py set NAME                  set NAME to the value read from stdin
  setup_helper.py unset NAME                remove NAME
  setup_helper.py bot-username              read a bot token from stdin, print its username
                                            exit 0: token works, stdout = username
                                            exit 1: Telegram rejected the token (or it is
                                                    malformed)
                                            exit 3: could not reach Telegram (DNS,
                                                    connection, timeout, proxy, 5xx); stdout =
                                                    a short reason without the token
  setup_helper.py new-code                  print a fresh one-time pairing code
  setup_helper.py brand                     read a bot token from stdin, apply the kickagents
                                            name, avatar, texts and command menu; prints one
                                            line per step

Exit code 2 always means a usage error.
Secrets are passed on stdin, never as arguments (arguments are visible in `ps`).
"""

import json
import os
import secrets
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import branding, envfile  # noqa: E402
from agentbot.config import api_url  # noqa: E402

SECRETS = os.environ.get("TG_AGENT_SECRETS_FILE") or os.path.join(ROOT, "secrets.env")


# Exit codes of `bot-username` (install.sh relies on them).
EXIT_OK, EXIT_REJECTED, EXIT_NETWORK = 0, 1, 3
# HTTP statuses with which Telegram itself says "this token is not valid".
REJECTED_HTTP = (401, 404)


def check_token(token):
    """Ask Telegram's getMe about a bot token.

    Returns (status, detail): ("ok", username), ("rejected", "") or ("network", reason).
    Only a 401/404 from Telegram (or a malformed token) is "rejected"; DNS, connection,
    timeout, proxy errors, 5xx and garbled answers are "network", so a good token is not
    thrown away when the machine cannot reach Telegram. `reason` never contains the token.
    """
    token = token.strip()
    if not token or any(c.isspace() for c in token):
        return "rejected", ""
    try:
        with urllib.request.urlopen(f"{api_url(token)}getMe",
                                    timeout=15) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in REJECTED_HTTP:
            return "rejected", ""
        return "network", _scrub(f"HTTP {e.code}", token)
    except urllib.error.URLError as e:
        return "network", _scrub(str(e.reason), token)
    except (OSError, ValueError) as e:  # timeouts, resets, non-JSON answers (captive portal)
        return "network", _scrub(f"{type(e).__name__}: {e}", token)
    if not isinstance(data, dict):
        return "network", "unexpected answer"
    result = data.get("result") or {}
    if data.get("ok") and result.get("is_bot") and result.get("username"):
        return "ok", result["username"]
    return "rejected", ""


def _scrub(text, token):
    return " ".join(text.replace(token, "***").split())[:200]


def bot_username(token):
    """Username for a working bot token, else None (rejected or unreachable)."""
    status, detail = check_token(token)
    return detail if status == "ok" else None


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "get" and len(argv) == 3:
        print(envfile.read(SECRETS).get(argv[2], ""))
    elif cmd == "set" and len(argv) == 3:
        envfile.set_vars(SECRETS, {argv[2]: sys.stdin.read().strip()})
    elif cmd == "unset" and len(argv) == 3:
        envfile.set_vars(SECRETS, {argv[2]: None})
    elif cmd == "bot-username" and argv[2:] == []:
        status, detail = check_token(sys.stdin.read())
        if status == "network":
            print(detail)
            return EXIT_NETWORK
        if status != "ok":
            return EXIT_REJECTED
        print(detail)
    elif cmd == "brand" and argv[2:] == []:
        for step, ok, message in branding.apply(sys.stdin.read()):
            print(f"ok {step}" if ok else f"warn {step}: {message}")
    elif cmd == "new-code":
        print(secrets.token_urlsafe(12))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
