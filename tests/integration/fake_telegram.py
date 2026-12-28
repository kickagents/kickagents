"""A local fake of the Telegram Bot API for integration tests (stdlib only).

The real bot process talks to it over HTTP (TG_AGENT_API_BASE). Tests push user updates
(`push_text`, `push_callback`, `push_document`) and read what the bot did (`calls`,
`chat_text`, `wait_for`). Nothing leaves the machine.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SPEC_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "contract", "bot_api_spec.json")


def load_spec():
    try:
        with open(SPEC_PATH, encoding="utf-8") as f:
            return json.load(f)["methods"]
    except (OSError, ValueError, KeyError):
        return None



_HTML_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a",
              "blockquote", "tg-spoiler", "span", "tg-emoji"}
_TAG = re.compile(r"<(/?)([a-zA-Z-]+)([^>]*)>")


def parse_html(text):
    """What Telegram does with parse_mode=HTML: check the tags (only the supported ones,
    properly nested) and return the plain text the user sees, or None for a 400."""
    out, stack, pos = [], [], 0
    for m in _TAG.finditer(text):
        out.append(text[pos:m.start()])
        pos = m.end()
        closing, name = m.group(1) == "/", m.group(2).lower()
        if name not in _HTML_TAGS:
            return None
        if closing:
            if not stack or stack[-1] != name:
                return None
            stack.pop()
        else:
            stack.append(name)
    out.append(text[pos:])
    if stack or "<" in "".join(out):
        return None
    plain = "".join(out)
    return (plain.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
            .replace("&amp;", "&"))


MAX_TEXT_UNITS = 4096                  # sendMessage / editMessageText, after entity parsing
MAX_CAPTION_UNITS = 1024


def utf16_len(text):
    """Telegram measures text (limits, entity offsets) in UTF-16 code units: a character
    beyond U+FFFF (most emoji) counts twice."""
    return len(text.encode("utf-16-le")) // 2


class FakeTelegram:
    def __init__(self, token="123:TEST", port=0):
        self.token = token
        self.cond = threading.Condition()
        self.updates = []              # pending updates (dicts without update_id)
        self.next_update_id = 1
        self.next_message_id = 1000
        self.calls = []                # every Bot API call: {"method", "params", "t"}
        self.messages = {}             # message_id -> {"chat_id", "text", "markup", "edits"}
        self.files = {}                # file_id -> (file_path, bytes) for getFile + download
        # method -> failures to return before succeeding: a status code, or a dict
        # {"code": 429, "retry_after": 3, "chat_id": 1001} (only calls for that chat match)
        self.fail_next = {}
        self.retry_after = 1           # retry_after of a 429 given as a bare status code
        # CORE-E2E-21: a getUpdates with offset >= this never reaches "Telegram": it hangs
        # without confirming anything, like a request cut off by a crash, and is counted
        self.freeze_from_offset = None
        self.frozen_polls = 0
        # Strict like the real API: every call is checked against the official Bot API
        # snapshot (tests/contract/bot_api_spec.json); a mismatch is answered with an error
        # and recorded here so a test fails with the reason.
        self.spec = load_spec()
        self.violations = []
        self.pushed_callbacks = []     # callback_query ids the "user" pressed
        self.answered = {}             # callback_query id -> number of answerCallbackQuery
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # -- lifecycle --
    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # -- what the user does --
    def _push(self, update):
        with self.cond:
            update["update_id"] = self.next_update_id
            self.next_update_id += 1
            self.updates.append(update)
            self.cond.notify_all()

    def _msg(self, user_id, chat_type="private", **extra):
        with self.cond:
            self.next_message_id += 1
            mid = self.next_message_id
        m = {"message_id": mid, "date": int(time.time()),
             "chat": {"id": user_id, "type": chat_type},
             "from": {"id": user_id, "is_bot": False, "first_name": "Test"}}
        m.update(extra)
        return m

    def push_update(self, update):
        """Any other update (pre_checkout_query, successful_payment, ...), as given."""
        self._push(dict(update))

    def push_text(self, user_id, text, chat_type="private"):
        self._push({"message": self._msg(user_id, chat_type, text=text)})

    def push_document(self, user_id, filename, data, caption="", media_group_id=None):
        file_id = f"file-{len(self.files) + 1}"
        self.files[file_id] = (f"documents/{file_id}-{filename}", data)
        extra = {"document": {"file_id": file_id, "file_unique_id": file_id, "file_name": filename}}
        if caption:
            extra["caption"] = caption
        if media_group_id:
            extra["media_group_id"] = media_group_id
        self._push({"message": self._msg(user_id, **extra)})

    def push_callback(self, user_id, data, message_id, strict=True):
        """Press a button. `strict`: only a button the bot actually sent on that message
        (as a real client can only press what it shows); pass False to simulate a forged or
        stale callback on purpose."""
        msg = self.messages.get(message_id, {})
        if strict:
            buttons = [b.get("callback_data") for row in
                       ((msg.get("markup") or {}).get("inline_keyboard") or []) for b in row]
            if data not in buttons:
                raise AssertionError(f"no button {data!r} on message {message_id}: {buttons}")
        cid = f"cbq-{self.next_update_id}"
        self.pushed_callbacks.append(cid)
        self._push({"callback_query": {
            "id": cid, "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "message": {"message_id": message_id, "chat": {"id": msg.get("chat_id", user_id),
                                                            "type": "private"},
                        "text": msg.get("text", "")}}})

    # -- what the bot did --
    def calls_of(self, method):
        with self.cond:
            return [c for c in self.calls if c["method"] == method]

    def chat_messages(self, chat_id):
        """Current text of every message the bot sent to chat_id (after edits), in order."""
        with self.cond:
            return [m for _, m in sorted(self.messages.items()) if m["chat_id"] == chat_id]

    def chat_text(self, chat_id):
        return "\n".join(m["text"] for m in self.chat_messages(chat_id) if not m.get("deleted"))

    def wait_for(self, predicate, timeout=10.0, what="condition"):
        """Wait until predicate() is truthy; return its value or raise AssertionError."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                v = predicate()
                if v:
                    return v
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"timed out waiting for {what() if callable(what) else what}")
                self.cond.wait(min(left, 0.2))

    def wait_text(self, chat_id, needle, timeout=10.0):
        return self.wait_for(lambda: needle in self.chat_text(chat_id), timeout,
                             lambda: f"{needle!r} in chat {chat_id}; chat so far:\n{self.chat_text(chat_id)}")

    def find_button(self, chat_id, data_prefix):
        """(message_id, callback_data) of the newest inline button whose data starts with prefix."""
        for m in reversed(self.chat_messages(chat_id)):
            for row in (m.get("markup") or {}).get("inline_keyboard", []):
                for b in row:
                    if b.get("callback_data", "").startswith(data_prefix):
                        return m["message_id"], b["callback_data"]
        return None

    # -- HTTP side --
    def _handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):           # keep test output clean
                pass

            def do_GET(self):
                prefix = f"/file/bot{fake.token}/"
                if self.path.startswith(prefix):
                    want = self.path[len(prefix):]
                    for fp, data in fake.files.values():
                        if fp == want:
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            self.wfile.write(data)
                            return
                api = f"/bot{fake.token}/"
                if self.path.startswith(api):          # Bot API calls work over GET too (getMe)
                    method, _, query = self.path[len(api):].partition("?")
                    params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
                    self._reply(*fake._dispatch(method, params))
                    return
                if self._wrong_token():
                    return
                self.send_error(404)

            def _wrong_token(self):
                """Another bot token: 401 with Telegram's own body (a revoked token)."""
                if not self.path.startswith("/bot"):
                    return False
                self._reply(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
                return True

            def do_POST(self):
                prefix = f"/bot{fake.token}/"
                if not self.path.startswith(prefix):
                    if not self._wrong_token():
                        self.send_error(404)
                    return
                method = self.path[len(prefix):]
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                ctype = self.headers.get("Content-Type", "")
                if ctype.startswith("multipart/form-data"):
                    params = _parse_multipart(body, ctype)
                elif ctype.startswith("application/json"):
                    params = _flatten_json(body)
                else:
                    params = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}
                self._reply(*fake._dispatch(method, params))

            def _reply(self, status, payload):
                try:
                    self._send_json(status, payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass                         # the bot gave up on this request (cancel, stop)

            def _send_json(self, status, payload):
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return H

    def check_contract(self, method, params):
        """None if the call fits the Bot API snapshot, else the error description."""
        if self.spec is None:
            return None
        if method not in self.spec:
            return f"Not Found: method {method} does not exist in Bot API"
        known = self.spec[method]
        unknown = sorted(set(params) - set(known))
        if unknown:
            return f"Bad Request: unknown parameter(s) {unknown} for {method}"
        missing = sorted(k for k, required in known.items() if required and k not in params)
        if missing:
            return f"Bad Request: missing required parameter(s) {missing} for {method}"
        return None

    def _dispatch(self, method, params):
        problem = self.check_contract(method, params)
        if problem:
            with self.cond:
                self.calls.append({"method": method, "params": params, "t": time.monotonic()})
                self.violations.append(problem)
            code = 404 if problem.startswith("Not Found") else 400
            return code, {"ok": False, "error_code": code, "description": problem}
        with self.cond:
            self.calls.append({"method": method, "params": params, "t": time.monotonic()})
            self.cond.notify_all()
            failure = self._take_failure(method, params)
            if failure is not None:
                code, retry_after = failure
                body = {"ok": False, "error_code": code, "description": "fake failure"}
                if code == 429:
                    body["description"] = f"Too Many Requests: retry after {retry_after}"
                    body["parameters"] = {"retry_after": retry_after}
                return code, body
        if method == "getUpdates":
            if self._frozen(params):
                return 502, {"ok": False, "error_code": 502, "description": "Bad Gateway"}
            return 200, {"ok": True, "result": self._take_updates(params)}
        with self.cond:
            try:
                body = self._apply(method, params)
                return (200 if body.get("ok") else body.get("error_code", 400)), body
            finally:
                self.cond.notify_all()

    def _take_failure(self, method, params):
        """(code, retry_after) of the first queued failure that matches this call, or None.
        Caller holds self.cond."""
        fails = self.fail_next.get(method) or []
        for i, f in enumerate(fails):
            if isinstance(f, dict):
                if "chat_id" in f and str(params.get("chat_id")) != str(f["chat_id"]):
                    continue
                fails.pop(i)
                return int(f.get("code", 429)), f.get("retry_after", self.retry_after)
            fails.pop(i)
            return int(f), self.retry_after
        return None

    def _frozen(self, params):
        """CORE-E2E-21: hold a getUpdates that must not confirm its offset. Returns True
        when the call was held (it is then answered with an error, never with updates)."""
        with self.cond:
            limit = self.freeze_from_offset
            if limit is None or int(params.get("offset") or 0) < limit:
                return False
            self.frozen_polls += 1
            self.cond.notify_all()
            while self.freeze_from_offset is not None:
                self.cond.wait(0.05)
            return True

    def _take_updates(self, params):
        offset = int(params.get("offset") or 0)
        deadline = time.monotonic() + min(float(params.get("timeout") or 0), 0.5)
        with self.cond:
            self.updates = [u for u in self.updates if u["update_id"] >= offset]
            while not self.updates and time.monotonic() < deadline:
                self.cond.wait(0.05)
            return list(self.updates)

    def _apply(self, method, params):
        if method in ("sendMessage", "sendDocument", "sendPhoto"):
            self.next_message_id += 1
            mid = self.next_message_id
            chat_id = int(params.get("chat_id"))
            markup = params.get("reply_markup")
            text = params.get("text") or params.get("caption") or ""
            if params.get("parse_mode") == "HTML":
                text = parse_html(text)
                if text is None:
                    return {"ok": False, "error_code": 400,
                            "description": "Bad Request: can't parse entities"}
            too_long = self._too_long(method, text)
            if too_long:
                return too_long
            if method != "sendMessage":
                doc = params.get("document") or params.get("photo") or {}
                text = f"[document {doc.get('filename', '?')}] {text}".strip()
            self.messages[mid] = {"message_id": mid, "chat_id": chat_id, "text": text,
                                  "markup": json.loads(markup) if markup else None,
                                  "edits": 0, "method": method,
                                  "document": params.get("document")}
            return {"ok": True, "result": {"message_id": mid, "chat": {"id": chat_id},
                                           "date": int(time.time()), "text": text}}
        if method == "answerCallbackQuery":
            qid = params.get("callback_query_id")
            self.answered[qid] = self.answered.get(qid, 0) + 1
            if self.answered[qid] > 1:            # the real API refuses a second answer
                return {"ok": False, "error_code": 400,
                        "description": "Bad Request: query is too old and response timeout "
                                       "expired or query ID is invalid"}
            return {"ok": True, "result": True}
        if method == "editMessageText":
            m = self.messages.get(int(params.get("message_id") or 0))
            if not m:
                return {"ok": False, "error_code": 400, "description": "message not found"}
            new_markup = json.loads(params["reply_markup"]) if params.get("reply_markup") else None
            if params.get("parse_mode") == "HTML":
                params = dict(params, text=parse_html(params.get("text", "")))
                if params["text"] is None:
                    return {"ok": False, "error_code": 400,
                            "description": "Bad Request: can't parse entities"}
            too_long = self._too_long(method, params.get("text", ""))
            if too_long:
                return too_long
            if m["text"] == params.get("text", "") and \
                    (m["markup"] or {"inline_keyboard": []}) == (new_markup or {"inline_keyboard": []}):
                return {"ok": False, "error_code": 400, "description":
                        "Bad Request: message is not modified: specified new message content "
                        "and reply markup are exactly the same as a current content and reply "
                        "markup of the message"}
            m["text"] = params.get("text", "")
            m["edits"] += 1
            if "reply_markup" in params:
                m["markup"] = json.loads(params["reply_markup"]) if params["reply_markup"] else None
            return {"ok": True, "result": {"message_id": m["message_id"]}}
        if method == "editMessageReplyMarkup":
            m = self.messages.get(int(params.get("message_id") or 0))
            if not m:
                return {"ok": False, "error_code": 400, "description": "message not found"}
            m["markup"] = json.loads(params["reply_markup"]) if params.get("reply_markup") else None
            return {"ok": True, "result": {"message_id": m["message_id"]}}
        if method == "deleteMessage":
            m = self.messages.get(int(params.get("message_id") or 0))
            if m:
                m["deleted"] = True
            return {"ok": True, "result": True}
        if method == "getFile":
            fid = params.get("file_id")
            if fid in self.files:
                return {"ok": True, "result": {"file_id": fid, "file_path": self.files[fid][0]}}
            return {"ok": False, "error_code": 400, "description": "file not found"}
        if method == "getMe":
            return {"ok": True, "result": {"id": 42, "is_bot": True, "username": "test_bot"}}
        # setMyCommands, answerCallbackQuery, sendChatAction, setMyName, ... : accept
        return {"ok": True, "result": True}


    def _too_long(self, method, text):
        """The real API refuses a text over 4096 UTF-16 units (a caption over 1024)."""
        limit = MAX_TEXT_UNITS if method in ("sendMessage", "editMessageText") \
            else MAX_CAPTION_UNITS
        if utf16_len(text) <= limit:
            return None
        with self.cond:
            self.violations.append(f"{method}: text of {utf16_len(text)} UTF-16 units "
                                   f"(limit {limit})")
        return {"ok": False, "error_code": 400,
                "description": "Bad Request: message is too long"}


def _flatten_json(body):
    """A JSON request body (as other Bot API clients send, e.g. the store bot) in the shape
    of a form: objects and arrays as JSON text, numbers and booleans as text."""
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for name, value in data.items():
        if isinstance(value, (dict, list)):
            out[name] = json.dumps(value)
        elif isinstance(value, bool):
            out[name] = "true" if value else "false"
        elif value is not None:
            out[name] = str(value)
    return out


def _parse_multipart(body, ctype):
    """Form fields as str; file fields as {"filename", "size", "data"}."""
    import email.parser
    import email.policy
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
    out = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        data = part.get_payload(decode=True) or b""
        if filename:
            out[name] = {"filename": filename, "size": len(data), "data": data}
        else:
            out[name] = data.decode("utf-8", "replace")
    return out


__all__ = ["FakeTelegram"]
