"""Small on-disk persistence: per-chat context + an in-flight journal.

Survives restarts (e.g. launchd KeepAlive killing the process mid-request): chat
context (cwd/backend/session/models) is restored, and any request that was running
when the process died is reported to the user on startup instead of vanishing (with the
agent, the folder and the live card, so the dead Stop button can be removed).
"""

import json
import logging
import os
import threading
import time

from . import logs, oscompat, redact

logger = logging.getLogger(__name__)

_FIELDS = ("cwd", "backend", "session", "active",
           "claude_model", "cursor_model", "codex_model",
           "claude_effort", "cursor_effort", "codex_effort",
           "pending_continue",             # armed auto-continue survives a restart
           "setup_prompted",              # no repeated setup prompt after each restart
           "keyboard")                    # the quick-button layout already sent

# in-flight journal: fields added while the run goes on; entries older than this are stale
_INFLIGHT_LATE = ("card", "pid")
INFLIGHT_MAX_AGE_SEC = 24 * 3600
# Telegram keeps an unconfirmed update for 24 hours; update ids are sequential while a bot
# gets updates (they restart at a random number only after a week without any)
UPDATE_REPLAY_MAX_AGE_SEC = 24 * 3600
# only the last few ids can come back after a crash: a far lower id is a new sequence
UPDATE_REPLAY_WINDOW = 1000


class Persist:
    def __init__(self, path):
        self.path = os.path.expanduser(path)
        self._lock = threading.Lock()          # poll thread + worker threads share this
        self.data = {"chats": {}, "inflight": {}, "updates": {}}
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                # keep only well-formed sections: a damaged file must never stop the bot
                for key in ("chats", "inflight", "updates"):
                    if isinstance(loaded.get(key), dict):
                        self.data[key] = loaded[key]
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass

    def _write(self):
        # caller holds self._lock; snapshot under the lock so no thread mutates mid-dump
        tmp = self.path + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # holds prompts
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
            oscompat.make_private(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError as e:
            # a full disk or a read-only home: the bot goes on, sessions are not kept
            logs.warn_now_and_then(logger, "state:" + self.path,
                                   "cannot save the chat state to %s: %s", self.path, e)
            try:
                os.unlink(tmp)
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

    def mark_update(self, update_id, bot=""):
        """The poll loop is about to handle this update. Telegram learns that it was handled
        only with the next getUpdates, so a crash in between would hand it out again after
        the restart and run the same prompt twice (CORE-E2E-21). `bot`: the bot's id (the
        token's public part), as update ids are counted per bot."""
        with self._lock:
            self.data["updates"] = {"last": int(update_id), "t": time.time(), "bot": str(bot)}
            self._write()

    def handled_upto(self, bot="", max_age=UPDATE_REPLAY_MAX_AGE_SEC, now=None):
        """The id of the last update this bot handled before a restart, or None if there is
        none recent enough to come back from Telegram (or it was another bot's)."""
        info = self.data.get("updates")
        if not isinstance(info, dict):
            return None
        last, t = info.get("last"), info.get("t")
        now = time.time() if now is None else now
        # no upper bound on t: after a power loss a box without a battery-backed clock can
        # boot minutes behind, and a mark "from the future" is still the last one handled
        if not _positive_int(last) or not isinstance(t, (int, float)) or \
                t < now - max_age or str(info.get("bot", "")) != str(bot):
            return None
        return last


    def inflight_set(self, chat_id, prompt, backend="", cwd=""):
        """A run started: remember enough to tell the owner about it after a restart.
        The prompt is masked like an outgoing message: owners paste tokens into prompts."""
        with self._lock:
            self.data["inflight"][str(chat_id)] = {
                "prompt": redact.redact(str(prompt))[:200], "backend": str(backend or ""),
                "cwd": str(cwd or ""), "started": time.time()}
            self._write()

    def inflight_update(self, chat_id, **fields):
        """Add what is known later (the live card's message id `card`, the agent's `pid`)
        to the running entry. Nothing happens when the run already ended."""
        fields = {k: v for k, v in fields.items() if k in _INFLIGHT_LATE and _positive_int(v)}
        if not fields:
            return
        with self._lock:
            entry = self.data["inflight"].get(str(chat_id))
            if not isinstance(entry, dict):
                return
            if all(entry.get(k) == v for k, v in fields.items()):
                return
            entry.update(fields)
            self._write()

    def inflight_clear(self, chat_id):
        with self._lock:
            if self.data["inflight"].pop(str(chat_id), None) is not None:
                self._write()

    def pop_pending(self, max_age=INFLIGHT_MAX_AGE_SEC, now=None):
        """The runs that were still going when the bot stopped, as dicts (chat_id, prompt,
        backend, cwd, started, card, pid; unknown ones empty), and forget them. Entries
        older than `max_age` and damaged ones are dropped silently. An entry from an older
        version (just the prompt text) is kept with the rest unknown."""
        with self._lock:
            pending = list(self.data.get("inflight", {}).items())
            if pending:
                self.data["inflight"] = {}
                self._write()
        now = time.time() if now is None else now
        out = []
        for c, entry in pending:
            try:
                item = _pending_entry(int(c), entry, now, max_age)
            except (ValueError, TypeError, OverflowError):
                item = None                       # a damaged journal entry: drop it
            if item is not None:
                out.append(item)
        return out


def _pending_entry(chat_id, entry, now, max_age):
    if isinstance(entry, str):                    # older versions: the prompt only
        entry = {"prompt": entry}
    if not isinstance(entry, dict):
        return None
    started = entry.get("started")
    if started is not None:
        started = float(started)
        if not now - max_age <= started <= now + 60:
            return None                           # too old (or a clock far off): skip
    item = {"chat_id": chat_id, "started": started}
    for key in ("prompt", "backend", "cwd"):
        value = entry.get(key)
        item[key] = value if isinstance(value, str) else ""
    for key in _INFLIGHT_LATE:
        value = entry.get(key)
        item[key] = value if _positive_int(value) else None
    return item


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def replayed(update_id, handled):
    """True for an update that was handled before the restart (see Persist.mark_update):
    at or below the last handled id, within the few ids a crash can bring back."""
    return handled is not None and handled - UPDATE_REPLAY_WINDOW < update_id <= handled
