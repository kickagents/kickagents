"""Send a secret file masked, and the real one only when the owner asks for it.

`agent._send_new_files` hands every secret-looking file (`secretfiles.is_secret_file`),
new or named in `[[send: path]]`, to `send_secret`. It sends the masked copy (or, for keys,
certificates and binary content, a "not sent" note) and a message with two buttons:

- "⚠️ Send unmasked" sends the file itself, read from disk at that moment. A file that
  changed since is sent and the message says so; one that is gone is not;
- "Keep masked" removes the buttons.

The buttons carry a random token (`sf:<token>:y|n`, well under Telegram's 64 bytes). Offers
live in memory only and expire after OFFER_TTL_SEC: a tap after that or after a restart is
answered "expired". Only allowed users reach here (commands.handle_callback), and an offer
only answers in the chat it was made for. With TG_AGENT_REDACT_SECRETS=0 nothing here runs:
files go out as they are.
"""

from __future__ import annotations

import os
import secrets
import shutil
import tempfile
import threading
import time

from . import navigation, outputs, render, secretfiles

PREFIX = "sf:"
OFFER_TTL_SEC = 3600

_offers: dict = {}          # token -> _Offer
_lock = threading.Lock()


class _Offer:
    __slots__ = ("chat_id", "path", "label", "signature", "expires", "text")

    def __init__(self, chat_id, path, label, signature, text):
        self.chat_id, self.path, self.label = chat_id, path, label
        self.signature, self.text = signature, text
        self.expires = time.monotonic() + OFFER_TTL_SEC


def _signature(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _send_masked(send, chat_id, path, label, content):
    """The masked copy under the file's own name, from a temp folder (never the project)."""
    tmp = tempfile.mkdtemp(prefix="kickagents-masked-")
    try:
        copy = os.path.join(tmp, os.path.basename(path))
        with open(copy, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        return bool(send(chat_id, copy, f"📎 {label} (secret values masked)"))
    except OSError:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _remember(chat_id, path, label, text):
    token = secrets.token_hex(8)
    now = time.monotonic()
    with _lock:
        for key in [k for k, o in _offers.items() if o.expires <= now]:
            del _offers[key]
        _offers[token] = _Offer(chat_id, path, label, _signature(path), text)
    return token


def markup(token):
    return {"inline_keyboard": [[
        {"text": render.SECRET_SEND_BUTTON, "callback_data": f"{PREFIX}{token}:y"},
        {"text": render.SECRET_KEEP_BUTTON, "callback_data": f"{PREFIX}{token}:n"}]]}


def send_secret(tg, send, chat_id, path, label, created=True):
    """Send `path` masked (or a note) plus the Send unmasked / Keep masked buttons.
    `created`: a new file of this turn (False: the agent asked for it with [[send:]])."""
    content = secretfiles.masked_content(path)
    masked = content is not None and _send_masked(send, chat_id, path, label, content)
    send_markup = getattr(tg, "send_markup", None)
    if send_markup is None:                 # no buttons possible: the safe part only
        if not masked:
            tg.send(chat_id, render.secret_note(label, path, created))
        return
    text = render.secret_offer_text(label, path, masked, created)
    send_markup(chat_id, text, markup(_remember(chat_id, path, label, text)))


def _take(token, chat_id):
    with _lock:
        offer = _offers.get(token)
        if offer is None or offer.chat_id != chat_id:
            return None
        del _offers[token]
    return offer if offer.expires > time.monotonic() else None


def on_callback(app, cbq, chat_id, data):
    """A tap on Send unmasked / Keep masked (routed by commands.handle_callback)."""
    cbq_id = cbq.get("id")
    _, _, rest = data.partition(PREFIX)
    token, _, choice = rest.partition(":")
    offer = _take(token, chat_id) if token else None
    if offer is None:
        app.tg.answer_cbq(cbq_id, "This button has expired")
        text = (cbq.get("message") or {}).get("text") or "🔒"
        app._edit_callback_message(cbq, render.secret_result(text, "expired"))
        return
    if choice != "y":
        app.tg.answer_cbq(cbq_id, "Kept masked")
        app._edit_callback_message(cbq, offer.text)          # same text, buttons removed
        return
    outcome = _send_original(app, chat_id, offer)
    app.tg.answer_cbq(cbq_id, "Sent" if outcome in ("sent", "changed") else "Not sent")
    app._edit_callback_message(cbq, render.secret_result(offer.text, outcome, offer.label))


def _send_original(app, chat_id, offer):
    path = offer.path
    if not os.path.isfile(path) or not navigation.is_allowed_path(app.cfg, path):
        return "gone"
    sig = _signature(path)
    if sig is None:
        return "gone"
    if sig[0] > outputs.MAX_BYTES:
        return "big"
    send = getattr(app.tg, "send_document", None)
    if send is None or not send(chat_id, path, f"📎 {offer.label} (unmasked)"):
        return "failed"
    return "sent" if sig == offer.signature else "changed"
