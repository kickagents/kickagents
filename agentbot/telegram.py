"""Telegram Bot API transport (stdlib urllib, long-polling)."""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import redact, render

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024


class Telegram:
    def __init__(self, cfg):
        self.api = cfg.api
        base = getattr(cfg, "api_base", "") or "https://api.telegram.org"
        self.file_api = f"{base}/file/bot{cfg.bot_token}/"
        self.text_transforms = []        # set by App from hooks (Pro formatting)
        self.redact_secrets = getattr(cfg, "redact_secrets", True)

    def get_file_path(self, file_id):
        try:
            r = self.call("getFile", {"file_id": file_id}, timeout=30)
            return r.get("result", {}).get("file_path")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] getFile: {e}", file=sys.stderr)
            return None

    def download(self, file_id, dest):
        """Download an attachment by file_id to dest. Returns True on success."""
        fp = self.get_file_path(file_id)
        if not fp:
            return False
        try:
            with urllib.request.urlopen(self.file_api + fp, timeout=60) as r:
                data = r.read()
            with open(dest, "wb") as f:
                f.write(data)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[warn] download: {e}", file=sys.stderr)
            return False

    def _safe(self, text):
        """Mask credentials in outgoing text (see redact.py) unless turned off."""
        return redact.redact(text) if self.redact_secrets and isinstance(text, str) else text

    def call(self, method, params, timeout=65):
        if "text" in params or "caption" in params:
            params = dict(params)
            for key in ("text", "caption"):
                if key in params:
                    params[key] = self._safe(params[key])
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(self.api + method, data=data)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def _raw_send(self, chat_id, text, parse_mode, retries=3):
        """Send one message, retrying transient failures and honoring 429 retry_after."""
        params = {"chat_id": chat_id, "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        for attempt in range(retries):
            try:
                self.call("sendMessage", params, timeout=30)
                return True
            except urllib.error.HTTPError as e:
                if e.code == 400:                      # bad markup -> caller falls back
                    print(f"[warn] sendMessage 400 ({parse_mode})", file=sys.stderr)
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
                print(f"[warn] sendMessage HTTP {e.code}: giving up", file=sys.stderr)
                return False
            except Exception as e:  # noqa: BLE001  (network blip etc.)
                if attempt < retries - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                print(f"[warn] sendMessage failed: {e}", file=sys.stderr)
                return False
        return False

    def send(self, chat_id, text):
        """Send as Telegram HTML; on a markup error fall back to plain text."""
        if not text:
            text = "(empty)"
        # mask secrets on the whole text first: masking each chunk after splitting would let a
        # secret that crosses a chunk boundary (a long private key) through in part
        text = self._safe(text)
        for transform in self.text_transforms:     # Pro: tables as cards, pretty JSON
            try:
                text = transform(text)
            except Exception as e:  # noqa: BLE001 - never lose a message over formatting
                print(f"[warn] text transform: {e}", file=sys.stderr)
        for chunk in render.split_md(text):
            html = render.md_to_html(chunk)
            if not self._raw_send(chat_id, html, "HTML"):
                self._raw_send(chat_id, render.strip_tags(html), None)

    def send_markup(self, chat_id, text, markup):
        """Plain-text message with an inline keyboard."""
        try:
            self.call("sendMessage", {"chat_id": chat_id, "text": text,
                                      "reply_markup": json.dumps(markup)}, timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] sendMessage(markup): {e}", file=sys.stderr)
            self.send(chat_id, text)

    def send_document(self, chat_id, path, caption=""):
        """Send a local file as a Telegram document. Returns True on success."""
        try:
            if os.path.getsize(path) > MAX_DOCUMENT_BYTES:
                return False
            filename = os.path.basename(path) or "file"
            filename = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
            boundary = f"----telegram-agent-bot-{int(time.time() * 1000)}"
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
            print(f"[warn] sendDocument: {e}", file=sys.stderr)
            return False

    def edit_message(self, chat_id, message_id, text, markup=None):
        """Edit a bot message and replace or remove its inline keyboard. Best-effort."""
        if not chat_id or not message_id:
            return False
        params = {"chat_id": chat_id, "message_id": message_id, "text": text}
        params["reply_markup"] = json.dumps(markup or {"inline_keyboard": []})
        try:
            self.call("editMessageText", params, timeout=15)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[warn] editMessageText: {e}", file=sys.stderr)
            return False

    def delete_message(self, chat_id, message_id):
        """Delete a message (e.g. the user's own message with a login code). Best-effort:
        Telegram lets a bot delete incoming private messages for 48 hours."""
        if not chat_id or not message_id:
            return False
        try:
            self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=15)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[warn] deleteMessage: {e}", file=sys.stderr)
            return False

    def answer_cbq(self, cbq_id, text=None):
        params = {"callback_query_id": cbq_id}
        if text:
            params["text"] = text
        try:
            self.call("answerCallbackQuery", params, timeout=15)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] answerCallbackQuery: {e}", file=sys.stderr)

    def set_menu(self, chat_id, commands):
        try:
            self.call("setMyCommands", {
                "commands": json.dumps(commands, ensure_ascii=False),
                "scope": json.dumps({"type": "chat", "chat_id": chat_id}),
            }, timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] setMyCommands: {e}", file=sys.stderr)

    def get_updates(self, offset, timeout=50):
        params = {"timeout": timeout,
                  "allowed_updates": json.dumps(["message", "callback_query"])}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params, timeout=timeout + 15)
