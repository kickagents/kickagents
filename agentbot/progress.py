"""Progress card: the agent's tool steps in one message, edited in place while it works.

A run reads like the old message stream, in order:

    [steps]  ->  agent text  ->  [steps]  ->  answer

Steps are formatted exactly like any other message (`render.md_to_html`: a shell command
is a highlighted code block, nothing is shortened). While the run is live the current
steps message carries a header (agent, project, elapsed time) and a Stop button and is
edited in place instead of new messages piling up; when the agent speaks, or the card is
full, it is closed and is then the plain old step message. The agent's own words go out
as normal formatted messages (`Runner.hold_text`); the last words are the answer, the one
message that notifies.
"""

import threading
import time

from . import render

MAX_CARD_CHARS = 3800          # UTF-16 units of the HTML: under Telegram's 4096 after parsing
CLOSE_RETRY_DELAYS = (5, 15, 45, 120)   # seconds between later tries of a failed closing edit
MAX_BACKOFF_WAIT_SEC = 30      # longest wait for Telegram's retry_after before a closing edit
TOOL_ICONS = "🔧📄✏️🔍🌐🌀🔔⏳⚠️💭📝🧩↳⛔🧹"


def fmt_elapsed(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s"
    return f"{sec // 3600}h {sec % 3600 // 60:02d}m"


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def is_agent_text(line):
    """True for the agent's own words (as opposed to a tool step or a status line). Every
    step starts with its icon (a command is "🔧 Bash" + a code block), so the words may hold
    code blocks of their own: an answer with a snippet is still the answer."""
    stripped = (line or "").strip()
    return bool(stripped) and stripped[0] not in TOOL_ICONS


class ProgressCard:
    """Tool steps as the old stream showed them (the same markdown -> Telegram HTML as any
    message: a command is a highlighted code block, nothing is shortened), in one message
    that is edited in place while the run is live, with a header (agent, project, elapsed
    time) and a Stop button. A closed card is exactly the old step message: no header, no
    button. A card that would pass Telegram's size limit is closed and a new one opens."""

    def __init__(self, tg, chat_id, title, stop_data, min_interval=2.5):
        self.tg, self.chat_id, self.title = tg, chat_id, title
        self.stop_data = stop_data
        self.min_interval = max(1.0, float(min_interval))
        self.lines = []               # raw step lines of the current card message
        self.total = 0                # steps of the whole run
        self.closed = 0               # cards closed because the agent spoke or it got full
        self.holding = False          # the agent's words are about to go out: no card now
        self.message_id = None
        self.spare = None             # an empty card the agent's next words are written into
        self.t0 = time.monotonic()
        self.last_edit = 0.0
        self.last_text = ""
        self.waiting = ""             # e.g. "waiting for your approval"
        self.dirty = False            # steps added since the last send/edit
        self.on_live = None           # callable(message_id): a new card with Stop was sent
        self.unclosed = []            # (message_id, text or None): closing edits that failed
        self.lock = threading.Lock()

    @property
    def steps(self):                  # kept for callers that count the current steps
        return self.lines

    @staticmethod
    def body(lines, transforms=()):
        """The steps as the old stream sent them: Pro text transforms (tables, JSON), then
        markdown -> Telegram HTML."""
        text = "\n".join(lines).strip("\n")
        for transform in transforms:
            try:
                text = transform(text)
            except Exception:  # noqa: BLE001 - never lose a step over formatting
                pass
        return render.md_to_html(text)

    def _body(self, lines):
        return self.body(lines, self.tg.text_transforms or ())

    def add(self, line):
        if not line or not line.strip():
            return
        line = line.strip("\n")
        with self.lock:
            self.total += 1
            self.dirty = True
            if render.tg_len(self._body([line])) > MAX_CARD_CHARS:        # one huge step (a long script)
                chunks = render.split_md(line)
                for chunk in chunks[:-1]:
                    self._close_locked()
                    self.tg.send(self.chat_id, chunk, silent=True)
                line = chunks[-1]
            if self.lines and render.tg_len(self._body(self.lines + [line])) > MAX_CARD_CHARS:
                self._close_locked()                           # full: a new card below
            self.lines.append(line)

    def _header(self, icon, note=""):
        head = f"{icon} <b>{esc(self.title)}</b> · {fmt_elapsed(time.monotonic() - self.t0)}"
        return head + (f"\n<i>{esc(note)}</i>" if note else "")

    def _markup(self):
        return {"inline_keyboard": [[{"text": "⏹ Stop", "callback_data": self.stop_data}]]}

    def _send(self, text, markup):
        return self.tg.send_card(self.chat_id, text, markup, html=True)

    def _edit(self, text, markup):
        self._wait_backoff()
        ok = self.tg.edit_message(self.chat_id, self.message_id, text, markup, html=True)
        if not ok and markup is None and self.message_id is not None:
            self.unclosed.append((self.message_id, text))     # retried at the end of the run
        return ok

    def orphan(self, message_id):
        """An empty card the agent's words could not be written into (the edit failed, the
        words went out as a new message): it still shows Stop, so close it at the end."""
        if message_id is not None:
            with self.lock:
                self.unclosed.append((message_id, None))

    def _retry_unclosed_locked(self, icon, attempt=0):
        """Closing edits that failed (the line to Telegram was down, CORE-E2E-27) leave a
        dead Stop button on a card: try them again when the run ends and, while the line
        is still down, a few more times later (CLOSE_RETRY_DELAYS)."""
        pending, self.unclosed = self.unclosed, []
        failed = []
        for mid, text in pending:
            text = text if text is not None else self._header(icon)
            self._wait_backoff()
            if not self.tg.edit_message(self.chat_id, mid, text, None, html=True):
                failed.append((mid, text))
        if failed and attempt < len(CLOSE_RETRY_DELAYS):
            self._schedule(CLOSE_RETRY_DELAYS[attempt],
                           lambda: self._retry_later(failed, icon, attempt + 1))

    def _retry_later(self, failed, icon, attempt):
        with self.lock:
            self.unclosed = failed + self.unclosed
            self._retry_unclosed_locked(icon, attempt)

    @staticmethod
    def _schedule(delay, fn):
        t = threading.Timer(delay, fn)
        t.daemon = True                  # never keeps the bot from exiting
        t.start()

    def _wait_backoff(self):
        """Telegram answered 429 with retry_after: an edit before then is refused again, and
        a refused final edit would leave the Stop button on a finished card. Live updates
        skip their turn instead (`update`); closing edits wait (capped) (CORE-E2E-22)."""
        until = getattr(self.tg, "retry_until", 0.0)
        if isinstance(until, (int, float)):
            left = until - time.monotonic()
            if left > 0:
                time.sleep(min(left, MAX_BACKOFF_WAIT_SEC))

    def update(self, force=False):
        """Send the card the first time, then edit it at most every `min_interval`."""
        with self.lock:
            now = time.monotonic()
            if self.message_id is None and not self.lines and self.holding and not self.waiting:
                return                           # the agent's words go first, then the card
            if not force and self.message_id and now - self.last_edit < self.min_interval:
                return
            if self.message_id and self.tg.backing_off():
                return                           # Telegram said 429: the dirty flag keeps it
            icon = "⏸" if self.waiting else "⏳"
            idle = "<i>working…</i>" if self.closed else "<i>starting…</i>"
            body = self._body(self.lines) if self.lines else idle
            text = self._header(icon, self.waiting) + "\n" + body
            self.dirty = False
            if text == self.last_text:
                return
            self.last_edit, self.last_text = now, text
            if self.message_id is None:
                self.message_id = self._send(text, self._markup())
                if self.message_id and self.on_live is not None:
                    try:
                        self.on_live(self.message_id)
                    except Exception:  # noqa: BLE001 - the journal never stops a card
                        pass
            else:
                self._edit(text, self._markup())

    def _close_locked(self):
        """Leave the current card as the plain step message and start a new one."""
        if self.message_id is not None:
            if self.lines:
                self._edit(self._body(self.lines), None)
            else:                                 # nothing shown yet: the words go into it
                self._park_locked()
        elif self.lines:                          # steps that never reached the chat
            self._send(self._body(self.lines), None)
        self.closed += 1
        self.lines, self.message_id, self.last_text = [], None, ""
        self.dirty = False

    def _park_locked(self):
        """Keep an empty card for the agent's next words (`take_spare`) instead of deleting
        it: a message the user saw appear never disappears."""
        self._close_spare_locked()
        self.spare = self.message_id

    def take_spare(self):
        """The empty card's message id to write the agent's words into, once."""
        with self.lock:
            spare, self.spare = self.spare, None
            return spare

    def _close_spare_locked(self, icon="✅"):
        if self.spare is not None:                # no words came for it: a plain header
            mid, self.message_id = self.message_id, self.spare
            self._edit(self._header(icon), None)
            self.message_id, self.spare = mid, None

    def close_spare(self, icon="✅"):
        """End of the run: an empty card nothing was written into keeps a plain header;
        cards whose closing edit failed get one more try."""
        with self.lock:
            self._close_spare_locked(icon)
            self._retry_unclosed_locked(icon)

    def split(self):
        """The agent is about to speak: close this card (or remove it if it shows nothing
        yet). The next step opens a new card below the agent's text."""
        with self.lock:
            self._close_locked()
            self.holding = True

    def resume(self):
        """The agent's words are out: show a fresh card (time, Stop) below them."""
        with self.lock:
            self.holding = False
        self.update(force=True)

    def finish(self, outcome):
        """outcome: 'done' | 'stopped' | 'failed'. Leaves the steps without the button;
        a stop or an error says so on top."""
        with self.lock:
            if outcome == "done":
                if self.lines:
                    if self.message_id is None:
                        self.message_id = self._send(self._body(self.lines), None)
                    else:
                        self._edit(self._body(self.lines), None)
                elif self.message_id is not None:          # a quick answer: written into it
                    self._park_locked()
                    self.message_id = None
                return
            word = "🛑 <b>Stopped</b>" if outcome == "stopped" else "⚠️ <b>Ended with an error</b>"
            text = f"{word} after {fmt_elapsed(time.monotonic() - self.t0)}"
            if self.lines:
                text += "\n" + self._body(self.lines)
            if self.message_id is None:
                self.message_id = self._send(text, None)
            else:
                self._edit(text, None)
