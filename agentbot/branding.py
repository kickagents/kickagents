"""kickagents branding for the owner's own bot: name, avatar, texts, command menu.

Applied by the installer without asking (`bin/setup_helper.py brand`); the owner can change any
of it later in BotFather. Every step is best effort: a failure is reported as a warning and
never stops the install.
"""

from __future__ import annotations

import json
import os
import uuid
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AVATAR_PATH = os.path.join(ROOT, "assets", "bot-avatar.jpg")

BOT_NAME = "kickagents"
DESCRIPTION = (
    "Your own coding-agent bot. Send a task and Claude Code, Cursor or Codex runs it on "
    "your computer, then reports back here. Only the owner can use this bot; your code "
    "and prompts never pass through a kickagents server."
)
SHORT_DESCRIPTION = "Your coding agents on your own computer, driven from your own private bot."


def default_commands():
    """The free command menu for the default scope (shown before pairing too)."""
    from .menus import DEFAULT_MENU_ORDER, MENU_DESCRIPTIONS, PRO_MENU_COMMANDS
    return [{"command": c, "description": MENU_DESCRIPTIONS[c]}
            for c in DEFAULT_MENU_ORDER if c not in PRO_MENU_COMMANDS]


def _multipart(fields, files):
    """Encode fields {name: str} and files {name: (filename, bytes, type)} as form-data."""
    boundary = "kickagents-" + uuid.uuid4().hex
    out = []
    for name, value in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                   .encode() + str(value).encode() + b"\r\n")
    for name, (filename, data, ctype) in files.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                   f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode()
                   + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def api_prefix():
    """`<Bot API server>/bot`, honouring TG_AGENT_API_BASE like the bot itself."""
    from .config import api_base
    return api_base() + "/bot"


class BrandingError(Exception):
    pass


def call(token, method, fields=None, files=None, urlopen=urllib.request.urlopen):
    """One Bot API call. Raises BrandingError with a message that never contains the token."""
    body, ctype = _multipart(fields or {}, files or {})
    from .config import api_url
    req = urllib.request.Request(api_url(token) + method, data=body,
                                 headers={"Content-Type": ctype})
    try:
        with urlopen(req, timeout=30) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("description", "")
        except Exception:  # noqa: BLE001
            detail = ""
        raise BrandingError(f"HTTP {e.code} {detail}".strip().replace(token, "***")) from None
    except Exception as e:  # noqa: BLE001 - network errors, bad JSON
        raise BrandingError(type(e).__name__ + ": " + str(e).replace(token, "***")) from None
    if not data.get("ok"):
        raise BrandingError(str(data.get("description", "request failed")).replace(token, "***"))
    return data


def apply(token, rename=True, avatar_path=AVATAR_PATH, urlopen=urllib.request.urlopen):
    """Apply the branding. Returns [(step, ok, message)]; never raises.

    `rename=False` keeps the bot's current name (used only by tests and callers that opt out).
    """
    token = token.strip()
    steps = []

    def run(step, method, fields=None, files=None):
        try:
            call(token, method, fields, files, urlopen=urlopen)
            steps.append((step, True, ""))
        except BrandingError as e:
            steps.append((step, False, str(e)))

    try:
        with open(avatar_path, "rb") as f:
            photo = f.read()
    except OSError as e:
        steps.append(("avatar", False, f"cannot read {os.path.basename(avatar_path)}: "
                                       f"{e.strerror}"))
    else:
        run("avatar", "setMyProfilePhoto",
            {"photo": json.dumps({"type": "static", "photo": "attach://avatar"})},
            {"avatar": ("avatar.jpg", photo, "image/jpeg")})
    run("description", "setMyDescription", {"description": DESCRIPTION})
    run("about", "setMyShortDescription", {"short_description": SHORT_DESCRIPTION})
    run("commands", "setMyCommands", {"commands": json.dumps(default_commands())})
    if rename:
        run("name", "setMyName", {"name": BOT_NAME})
    return steps
