"""Small on-disk persistence: per-chat context + an in-flight journal.

Survives restarts (e.g. launchd KeepAlive killing the process mid-request): chat
context (cwd/backend/session/models) is restored, and any request that was running
when the process died is reported to the user on startup instead of vanishing.
"""

import json
import os
import threading

from . import oscompat

_FIELDS = ("cwd", "backend", "session", "active",
           "claude_model", "cursor_model", "codex_model",
           "claude_effort", "cursor_effort", "codex_effort",
           "pending_continue",             # armed auto-continue survives a restart
           "setup_prompted",              # no repeated setup prompt after each restart
           "keyboard")                    # the quick-button layout already sent


class Persist:
    def __init__(self, path):
        self.path = os.path.expanduser(path)
        self._lock = threading.Lock()          # poll thread + worker threads share this
        self.data = {"chats": {}, "inflight": {}}
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                # keep only well-formed sections: a damaged file must never stop the bot
                for key in ("chats", "inflight"):
                    if isinstance(loaded.get(key), dict):
                        self.data[key] = loaded[key]
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass

    def _write(self):
        # caller holds self._lock; snapshot under the lock so no thread mutates mid-dump
        try:
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # holds prompts
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
            oscompat.make_private(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def save_chat(self, chat_id, st):
        with self._lock:
            self.data["chats"][str(chat_id)] = {k: getattr(st, k) for k in _FIELDS}
            self._write()

    def restore(self, store):
        for cid, info in self.data.get("chats", {}).items():
            try:
                st = store.get(int(cid))
            except (ValueError, TypeError):
                continue
            if not isinstance(info, dict):
                continue
            for k in _FIELDS:
                if k in info:
                    setattr(st, k, info[k])
            if st.active:
                st.backend_chosen = True
            st.proc = None
            st.running = False
            st.cancelled = False

    def inflight_set(self, chat_id, prompt):
        with self._lock:
            self.data["inflight"][str(chat_id)] = prompt[:200]
            self._write()

    def inflight_clear(self, chat_id):
        with self._lock:
            if self.data["inflight"].pop(str(chat_id), None) is not None:
                self._write()

    def pop_pending(self):
        with self._lock:
            pending = list(self.data.get("inflight", {}).items())
            if pending:
                self.data["inflight"] = {}
                self._write()
        out = []
        for c, p in pending:
            try:
                out.append((int(c), str(p)))
            except (ValueError, TypeError):
                continue                          # a damaged journal entry: drop it
        return out
