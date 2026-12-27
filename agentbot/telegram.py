"""Telegram Bot API transport (stdlib urllib, long-polling)."""

from __future__ import annotations

import inspect
import json
import logging
import os
import secrets
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any, Callable, Protocol

from . import redact, render

if TYPE_CHECKING:
    from .config import Config

logger = logging.getLogger(__name__)

Markup = dict[str, Any]          # an inline or reply keyboard, as the Bot API takes it

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024     # getFile refuses bigger files ("file is too big")


class Transport(Protocol):
    """What the rest of the bot (and Pro) may call on the transport. `Telegram` is the real
    one; test doubles implement the same methods with the same keywords, so the core never
    has to probe a transport for a method or a keyword."""

    text_transforms: list[Callable[[str], str]]

    def call(self, method: str, params: dict[str, Any], timeout: float = 65) -> Any: ...
    def send(self, chat_id: int, text: str, silent: bool = False,
             into: int | None = None) -> bool: ...
    def send_markup(self, chat_id: int, text: str, markup: Markup,
                    html: bool = False) -> None: ...
    def send_card(self, chat_id: int, text: str, markup: Markup | None = None,
                  html: bool = False, silent: bool = True) -> int | None: ...
    def send_keyboard(self, chat_id: int, text: str, markup: Markup) -> bool: ...
    def send_document(self, chat_id: int, path: str, caption: str = "") -> bool: ...
    def edit_message(self, chat_id: int, message_id: int | None, text: str,
                     markup: Markup | None = None, html: bool = False) -> bool: ...
    def delete_message(self, chat_id: int, message_id: int | None) -> bool: ...
    def answer_cbq(self, cbq_id: str | None, text: str | None = None) -> None: ...
    def set_menu(self, chat_id: int, commands: list[dict[str, str]]) -> None: ...
    def backing_off(self) -> bool: ...


class FileTooBig(Exception):
    """Telegram will not hand a bot this file: bots can download files up to 20 MB."""


class Telegram:
    def __init__(self, cfg: Config) -> None:
        self.api = cfg.api
        base = getattr(cfg, "api_base", "") or "https://api.telegram.org"
        self.file_api = f"{base}/file/bot{cfg.bot_token}/"
        if str(getattr(cfg, "api", "")).endswith("/test/"):    # Telegram's test environment
            self.file_api += "test/"
        self.text_transforms: list[Callable[[str], str]] = []   # set by App (Pro formatting)
        self.redact_secrets = getattr(cfg, "redact_secrets", True)
        self.retry_until = 0.0           # Telegram asked us to wait until then (429)

    def get_file_path(self, file_id: str) -> str | None:
        """The file's path on Telegram's file server, or None. Raises FileTooBig when
        Telegram refuses the file for its size."""
        try:
            r = self.call("getFile", {"file_id": file_id}, timeout=30)
            return r.get("result", {}).get("file_path")
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
            logger.warning("getFile: %s %s", e, body[:200])
            if "too big" in body.lower():
                raise FileTooBig() from None
            return None
        except Exception as e:  # noqa: BLE001
            logger.warning("getFile: %s", e)
            return None

    def download(self, file_id: str, dest: str) -> bool:
        """Download an attachment by file_id to dest. Returns True on success; raises
        FileTooBig for a file over Telegram's 20 MB bot download limit."""
        fp = self.get_file_path(file_id)
        if not fp:
            return False
        try:
            # streamed to disk: a file of up to 20 MB never sits in memory as a whole
            with urllib.request.urlopen(self.file_api + fp, timeout=60) as r, \
                    open(dest, "wb") as f:
                shutil.copyfileobj(r, f, 65536)
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("download: %s", e)
            try:
                os.remove(dest)                    # no half file left behind
            except OSError:
                pass
            return False

    def _safe(self, text: Any) -> Any:
        """Mask credentials in outgoing text (see redact.py) unless turned off."""
        return redact.redact(text) if self.redact_secrets and isinstance(text, str) else text

    def call(self, method: str, params: dict[str, Any], timeout: float = 65) -> Any:
        """POST one Bot API method; returns the decoded JSON answer. Masks `text` and
        `caption` first, so every send path must come through here."""
        if "text" in params or "caption" in params:
            params = dict(params)
            for key in ("text", "caption"):
                if key in params:
                    params[key] = self._safe(params[key])
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(self.api + method, data=data)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def _call_retrying(self, method: str, params: dict[str, Any], timeout: float,
                       retries: int = 2) -> Any:
        """call() that tries again after a network failure (connection reset, TLS cut off).
        Telegram's own answers (HTTPError: 400, 429...) are not retried here. A card or a
        button message lost to one network blip would leave a request waiting forever."""
        for attempt in range(retries):
            try:
                return self.call(method, params, timeout=timeout)
            except urllib.error.HTTPError:
                raise
            except Exception:  # network blip etc.: retried, the last one re-raised
                if attempt == retries - 1:
                    raise
                time.sleep(1.5)

    def _raw_send(self, chat_id: int, text: str, parse_mode: str | None, retries: int = 3,
                  silent: bool = False) -> bool:
        """Send one message, retrying transient failures and honoring 429 retry_after."""
        params = {"chat_id": chat_id, "text": text}
        if silent:                                   # routine status: no sound on the phone
            params["disable_notification"] = True
        if parse_mode:
            params["parse_mode"] = parse_mode
        for attempt in range(retries):
            try:
                self.call("sendMessage", params, timeout=30)
                return True
            except urllib.error.HTTPError as e:
                if e.code == 400:                      # bad markup -> caller falls back
                    logger.warning("sendMessage 400 (%s)", parse_mode)
                    return False
                wait = 1.5 * (attempt + 1)
                if e.code == 429:                      # respect Telegram's retry_after
                    try:
                        wait = json.load(e).get("parameters", {}).get("retry_after", wait)
                    except Exception:  # noqa: BLE001
                        pass
                if attempt < retries - 1:
                    time.sleep(min(float(wait), 30))
                    continue
                logger.warning("sendMessage HTTP %s: giving up", e.code)
                return False
            except Exception as e:  # noqa: BLE001  (network blip etc.)
                if attempt < retries - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                logger.warning("sendMessage failed: %s", e)
                return False
        return False

    def send(self, chat_id: int, text: str, silent: bool = False, into: int | None = None) -> bool:
        """Send as Telegram HTML; on a markup error fall back to plain text. `silent`: no
        notification sound (routine status lines; answers and questions do notify).
        `into`: the id of an empty bot message (a progress card that showed nothing yet)
        that becomes the first part of the text instead of a new message. Returns True if
        it did (an edit makes no sound)."""
        if not text:
            text = "(empty)"
        # mask secrets on the whole text first: masking each chunk after splitting would let a
        # secret that crosses a chunk boundary (a long private key) through in part
        text = self._safe(text)
        for transform in self.text_transforms:     # Pro: tables as cards, pretty JSON
            try:
                text = transform(text)
            except Exception as e:  # never lose a message over formatting
                logger.warning("text transform: %s", e, exc_info=True)
        used = False
        for chunk in render.split_md(text):
            html = render.md_to_html(chunk)
            if into and not used:
                used = self.edit_message(chat_id, into, html, None, html=True)
                if used:
                    continue
            extra = {"silent": True} if silent else {}
            if not self._raw_send(chat_id, html, "HTML", **extra):
                self._raw_send(chat_id, render.strip_tags(html), None, **extra)
        return used

    def send_markup(self, chat_id: int, text: str, markup: Markup, html: bool = False) -> None:
        """Message with an inline keyboard. Plain text, or Telegram HTML with `html`
        (retried as plain text if Telegram refuses the markup)."""
        params = {"chat_id": chat_id, "text": text, "reply_markup": json.dumps(markup)}
        if html:
            params["parse_mode"] = "HTML"
        try:
            self._call_retrying("sendMessage", params, timeout=30)
        except Exception as e:  # noqa: BLE001
            if html and getattr(e, "code", None) == 400:
                return self.send_markup(chat_id, render.strip_tags(text), markup)
            logger.warning("sendMessage(markup): %s", e)
            self.send(chat_id, render.strip_tags(text) if html else text)

    def send_keyboard(self, chat_id: int, text: str, markup: Markup) -> bool:
        """A silent message that installs a reply keyboard (quick buttons). True if sent."""
        try:
            self.call("sendMessage", {"chat_id": chat_id, "text": text,
                                      "disable_notification": True,
                                      "reply_markup": json.dumps(markup)}, timeout=30)
            return True
        except Exception as e:  # noqa: BLE001 - buttons are a convenience, never a blocker
            logger.warning("quick buttons: %s", e)
            return False

    def send_document(self, chat_id: int, path: str, caption: str = "") -> bool:
        """Send a local file as a Telegram document. Returns True on success."""
        try:
            if os.path.getsize(path) > MAX_DOCUMENT_BYTES:
                return False
            filename = os.path.basename(path) or "file"
            filename = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
            # random: a boundary must never occur inside the file it frames
            boundary = f"----kickagents-{secrets.token_hex(16)}"
            fields = {"chat_id": str(chat_id)}
            if caption:
                fields["caption"] = self._safe(str(caption))[:1024]
            parts = []
            for name, value in fields.items():
                parts.append(
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n".encode()
                )
            with open(path, "rb") as f:
                data = f.read()
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n".encode()
                + data + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(parts)
            req = urllib.request.Request(
                self.api + "sendDocument",
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            with urllib.request.urlopen(req, timeout=90) as r:
                return bool(json.load(r).get("ok"))
        except Exception as e:  # noqa: BLE001
            logger.warning("sendDocument: %s", e)
            return False

    def edit_message(self, chat_id: int, message_id: int | None, text: str,
                     markup: Markup | None = None, html: bool = False) -> bool:
        """Edit a bot message and replace or remove its inline keyboard. Best-effort.
        `html`: the text is Telegram HTML; if Telegram rejects the markup, it is retried
        as plain text."""
        if not chat_id or not message_id:
            return False
        params = {"chat_id": chat_id, "message_id": message_id, "text": text}
        params["reply_markup"] = json.dumps(markup or {"inline_keyboard": []})
        if html:
            params["parse_mode"] = "HTML"
        try:
            self._call_retrying("editMessageText", params, timeout=15)
            return True
        except Exception as e:  # noqa: BLE001
            if _not_modified(e):                  # same screen redrawn: nothing to do
                return True
            if html and getattr(e, "code", None) == 400:
                return self.edit_message(chat_id, message_id, render.strip_tags(text), markup)
            self._note_retry_after(e)
            logger.warning("editMessageText: %s", e)
            return False

    def delete_message(self, chat_id: int, message_id: int | None) -> bool:
        """Delete a message (e.g. the user's own message with a login code). Best-effort:
        Telegram lets a bot delete incoming private messages for 48 hours."""
        if not chat_id or not message_id:
            return False
        try:
            self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=15)
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("deleteMessage: %s", e)
            return False

    def send_card(self, chat_id: int, text: str, markup: Markup | None = None, html: bool = False,
                  silent: bool = True) -> int | None:
        """A message meant to be edited later (progress card, approval request). Returns
        its message_id, or None if it could not be sent. `html`: Telegram HTML, retried as
        plain text if the markup is refused. Silent by default: a card is progress, the
        answer that follows is the message that notifies."""
        params = {"chat_id": chat_id, "text": text}
        if silent:
            params["disable_notification"] = True
        if markup:
            params["reply_markup"] = json.dumps(markup)
        if html:
            params["parse_mode"] = "HTML"
        try:
            r = self._call_retrying("sendMessage", params, timeout=30)
            return (r.get("result") or {}).get("message_id")
        except Exception as e:  # noqa: BLE001
            if html and getattr(e, "code", None) == 400:
                return self.send_card(chat_id, render.strip_tags(text), markup, silent=silent)
            self._note_retry_after(e)
            logger.warning("sendMessage(card): %s", e)
            return None

    def _note_retry_after(self, err: Any) -> None:
        """On 429 remember until when Telegram asked us to wait (progress cards check it)."""
        if getattr(err, "code", None) != 429:
            return
        wait = 5.0
        try:
            wait = float(json.loads(_error_body(err)).get("parameters", {}).get("retry_after", wait))
        except Exception:  # noqa: BLE001
            pass
        self.retry_until = time.monotonic() + min(max(wait, 1.0), 300.0)

    def backing_off(self) -> bool:
        """True while Telegram's last 429 asked us to wait (progress cards skip edits)."""
        return time.monotonic() < self.retry_until

    def answer_cbq(self, cbq_id: str | None, text: str | None = None) -> None:
        """Answer a button tap (stops the spinner; `text` shows as a toast)."""
        params = {"callback_query_id": cbq_id}
        if text:
            params["text"] = text
        try:
            self.call("answerCallbackQuery", params, timeout=15)
        except Exception as e:  # noqa: BLE001
            logger.warning("answerCallbackQuery: %s", e)

    def set_menu(self, chat_id: int, commands: list[dict[str, str]]) -> None:
        try:
            self.call("setMyCommands", {
                "commands": json.dumps(commands, ensure_ascii=False),
                "scope": json.dumps({"type": "chat", "chat_id": chat_id}),
            }, timeout=30)
        except Exception as e:  # noqa: BLE001
            logger.warning("setMyCommands: %s", e)

    def get_updates(self, offset: int | None, timeout: int = 50) -> Any:
        params = {"timeout": timeout,
                  "allowed_updates": json.dumps(["message", "callback_query"])}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params, timeout=timeout + 15)


def send_quiet(tg: Any, chat_id: int, text: str) -> None:
    """Send a routine status line without a notification sound. A transport whose `send`
    has no `silent` keyword (an older one) gets a normal send; decided by its signature,
    so a TypeError raised inside a real send is never mistaken for that and resent."""
    if _takes_keyword(tg.send, "silent"):
        tg.send(chat_id, text, silent=True)
    else:
        tg.send(chat_id, text)


def _takes_keyword(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.name == name or p.kind is p.VAR_KEYWORD for p in params)


if TYPE_CHECKING:
    def _is_a_transport(tg: Telegram) -> Transport:     # mypy: Telegram implements it
        return tg


def _error_body(err: BaseException) -> str:
    """The body of a Bot API error answer. An HTTPError body can be read only once and two
    checks look at it (not modified? retry_after?), so it is kept on the error: reading it
    twice once turned a 429's retry_after into the 5 s default (CORE-E2E-22)."""
    cached = getattr(err, "_kickagents_body", None)
    if isinstance(cached, str):
        return cached
    try:
        body = err.read().decode("utf-8", "replace") if hasattr(err, "read") else ""
    except Exception:  # noqa: BLE001 - a body that cannot be read is no body
        body = ""
    try:
        err._kickagents_body = body  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - a read-only error object: read it again next time
        pass
    return body


def _not_modified(err: BaseException) -> bool:
    """True for Telegram's 400 "message is not modified" (an edit with identical content)."""
    if "message is not modified" in str(err):
        return True
    return "message is not modified" in _error_body(err)
