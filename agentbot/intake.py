"""Message intake of the App: batching albums and split texts, saving attachments,
claiming the chat and starting the agent worker."""

import logging
import os
import threading
import time

from . import backends, config, keyboard, navigation, oscompat, redact, telegram, ui
from .agent import run_stream
from .telegram import send_quiet

logger = logging.getLogger(__name__)

UPLOAD_KEEP_DAYS = 14       # files you sent the bot are deleted after this many days


def _prune_uploads(d, now=None):
    """Delete uploads older than UPLOAD_KEEP_DAYS (the agent has long been done with them)."""
    cutoff = (now or time.time()) - UPLOAD_KEEP_DAYS * 86400
    try:
        for e in os.scandir(d):
            if e.is_file(follow_symlinks=False) and e.stat(follow_symlinks=False).st_mtime < cutoff:
                os.remove(e.path)
    except OSError:
        pass


ALBUM_WINDOW_SEC = 1.5      # Telegram delivers an album as separate messages
SPLIT_MIN_LEN = 3500        # clients split text over 4096 chars into several messages
SPLIT_WINDOW_SEC = 2.0      # ...which arrive back to back; wait this long for the rest
STOPPING_GRACE_SEC = 3.0    # a stopped request releases the chat this soon after "Stopped"


def _attachment_meta(msg):
    """(file_id, filename) for a Telegram attachment, or None."""
    for kind, ext in (("document", ""), ("video", ".mp4"),
                      ("audio", ".mp3"), ("voice", ".ogg")):
        obj = msg.get(kind)
        if isinstance(obj, dict) and obj.get("file_id"):
            name = obj.get("file_name") or f"{kind}_{obj.get('file_unique_id', 'f')}{ext}"
            return obj["file_id"], name
    photo = msg.get("photo")
    if isinstance(photo, list) and photo:
        ph = photo[-1]                               # largest size
        return ph["file_id"], f"photo_{ph.get('file_unique_id', 'img')}.jpg"
    return None


class IntakeMixin:
    """Incoming messages: albums, long split texts, attachments, one request per chat,
    and starting the agent turn. Mixed into App."""

    # -- messages --
    def handle_message(self, msg):
        chat_id = msg["chat"]["id"]
        if msg.get("chat", {}).get("type") != "private":
            return                                   # private chats only (no group leaks)
        user_id = msg.get("from", {}).get("id")
        text = msg.get("text") or msg.get("caption") or ""
        if not self.cfg.allowed_ids:                 # no owner yet: pairing
            self.wiz().on_unpaired(chat_id, user_id, text)
            return
        if user_id not in self.cfg.allowed_ids:
            self.audit(event="denied", user_id=user_id)
            return
        st = self.store.get(chat_id)
        self._ensure_allowed_state(chat_id, st)
        att_meta = _attachment_meta(msg)             # (file_id, filename) or None

        wiz = self.wiz()
        if att_meta is None and text and wiz.on_text(chat_id, text):
            return                                   # a folder path typed in /setup
        if wiz.setup_pending() and text.split(maxsplit=1)[:1] not in (
                ["/setup"], ["/diag"], ["/whoami"], ["/help"], ["/license"]):
            wiz.remind(chat_id)                      # setup mode: no agent runs yet
            return

        if att_meta is None and keyboard.command_for(self, text):
            text = keyboard.command_for(self, text)  # a quick button under the text field
        elif att_meta is None and text and not text.startswith("/"):
            keyboard.ensure(self, chat_id, st)       # first task: show the quick buttons

        # plain-text-only paths (commands / resume picker) don't apply to attachments
        st.incoming_message_id = msg.get("message_id") or 0
        if att_meta is None and text and not text.startswith("/") and \
                self.hooks.emit("text", self, chat_id, st, text):
            return                                   # Pro consumed it (e.g. a login code)

        if att_meta is None:
            if text.startswith("/") and self.handle_command(chat_id, st, text):
                return
            # a long message comes as several; join the parts into one turn
            if len(text) >= SPLIT_MIN_LEN or chat_id in self._bursts:
                self._buffer_text(chat_id, user_id, text)
                return

        if len(text) > self.cfg.max_prompt_len:
            self.tg.send(chat_id, f"⛔ Message too long (>{self.cfg.max_prompt_len}).")
            return
        if att_meta and msg.get("media_group_id"):   # part of an album -> batch it
            self._buffer_album(chat_id, user_id, msg["media_group_id"], att_meta, text)
            return
        if not text and att_meta is None:
            self.tg.send(chat_id, "Send text, or a file/photo, to the agent.")
            return
        if not st.active and not self._start_or_hold(chat_id, st, user_id, text,
                                                     [att_meta] if att_meta else []):
            return
        if not self._claim(chat_id, st):
            return
        if att_meta:                           # downloads can take seconds: keep the poll loop free
            threading.Thread(target=self._deliver, args=(chat_id, st, user_id, text, [att_meta]),
                             daemon=True).start()
        else:
            self._deliver(chat_id, st, user_id, text, [])

    def _buffer_album(self, chat_id, user_id, group_id, meta, text):
        """Collect the messages of one album (shared media_group_id) and hand them
        to the agent as a single turn once the burst stops arriving."""
        key = (chat_id, group_id)
        with self._albums_lock:
            alb = self._albums.get(key)
            if alb is None:
                alb = self._albums[key] = {"metas": [], "text": "", "user_id": user_id,
                                           "timer": None}
            alb["metas"].append(meta)
            if text and not alb["text"]:            # the caption rides on one item only
                alb["text"] = text
            if alb["timer"]:
                alb["timer"].cancel()
            alb["timer"] = threading.Timer(ALBUM_WINDOW_SEC, self._flush_album, args=(key,))
            alb["timer"].daemon = True
            alb["timer"].start()

    def _buffer_text(self, chat_id, user_id, text):
        """Collect the parts of a long text that Telegram split into several
        messages; they are handed over as one turn once the burst stops."""
        with self._albums_lock:
            burst = self._bursts.get(chat_id)
            if burst is None:
                burst = self._bursts[chat_id] = {"parts": [], "user_id": user_id,
                                                 "timer": None}
            burst["parts"].append(text)
            if burst["timer"]:
                burst["timer"].cancel()
            burst["timer"] = threading.Timer(SPLIT_WINDOW_SEC, self._flush_text,
                                             args=(chat_id,))
            burst["timer"].daemon = True
            burst["timer"].start()

    def _flush_text(self, chat_id):
        with self._albums_lock:
            burst = self._bursts.pop(chat_id, None)
        if not burst:
            return
        text = "\n".join(burst["parts"])
        st = self.store.get(chat_id)
        if len(text) > self.cfg.max_prompt_len:
            self.tg.send(chat_id, f"⛔ Message too long (>{self.cfg.max_prompt_len}).")
            return
        if not st.active and not self._start_or_hold(chat_id, st, burst["user_id"], text, []):
            return
        if not self._claim(chat_id, st):
            return
        if len(burst["parts"]) > 1:
            self.tg.send(chat_id, f"🧩 Joined {len(burst['parts'])} parts of a long "
                                  f"message ({len(text)} chars) into one request.")
        self._deliver(chat_id, st, burst["user_id"], text, [])

    def _flush_album(self, key):
        with self._albums_lock:
            alb = self._albums.pop(key, None)
        if not alb:
            return
        chat_id = key[0]
        st = self.store.get(chat_id)
        if not st.active and not self._start_or_hold(chat_id, st, alb["user_id"], alb["text"],
                                                     alb["metas"]):
            return
        if not self._claim(chat_id, st):
            return
        self._deliver(chat_id, st, alb["user_id"], alb["text"], alb["metas"])

    # -- a task sent while no agent is active: start one, or keep the task until the
    #    missing choice (project / agent) is made, then run it without retyping
    def _ready_to_start(self, chat_id, st):
        """'' if a new session can start right now, else 'prj' or 'agt' (what is missing)."""
        self._apply_default_backend(st)
        if self.cfg.restrict_to_project and not navigation.project_for_path(self.cfg, st.cwd):
            return "prj"
        if not st.backend_chosen or not self._agent_allowed(0, st, st.backend, quiet=True):
            return "agt"
        return ""

    def _start_quietly(self, chat_id, st):
        st.active, st.session, st.pending_action = True, None, ""
        st.gen += 1
        self.set_menu_for(chat_id, st)
        self.persist.save_chat(chat_id, st)
        project = navigation.project_for_path(self.cfg, st.cwd)
        where = project.name if project else st.cwd
        send_quiet(self.tg, chat_id, f"▶️ {ui.AGENT_LABELS.get(st.backend, st.backend)} · "
                                     f"{where} · new session")

    def _start_or_hold(self, chat_id, st, user_id, text, metas):
        """True if the agent is now active and the task can run; otherwise the task is kept
        in `st.pending_prompt` and the missing picker is shown."""
        missing = self._ready_to_start(chat_id, st)
        if not missing:
            self._start_quietly(chat_id, st)
            return True
        st.pending_prompt = {"user_id": user_id, "text": text, "metas": list(metas)}
        what = "a project" if missing == "prj" else "the agent"
        ui.send(self, chat_id, st, missing, f"📝 Task saved. Pick {what} and it runs right away.")
        return False

    def run_pending_prompt(self, chat_id, st):
        """Run a task kept by `_start_or_hold` once the missing choice is made."""
        pending = st.pending_prompt
        if not pending or self._ready_to_start(chat_id, st):
            return False
        st.pending_prompt = None
        self._start_quietly(chat_id, st)
        if not self._claim(chat_id, st):
            return True
        args = (chat_id, st, pending["user_id"], pending["text"], pending["metas"])
        threading.Thread(target=self._deliver, args=args, daemon=True).start()
        return True

    def _claim(self, chat_id, st):
        """Mark the chat busy in one step, before slow work (downloads). The poll loop and the
        album/long-message timers can reach this at the same time; without the lock both could
        start an agent on the same session. Returns False (and says so) if a request runs."""
        deadline = time.monotonic() + STOPPING_GRACE_SEC
        while True:
            with self._run_lock:
                busy = st.running
                if not busy:
                    st.running = True
                    st.cancelled = False
                    break
                # a stopped request says "Stopped" a moment before it releases the chat:
                # wait for that instead of answering "already running"
                stopping = st.cancelled
            if not stopping or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if busy:
            self.tg.send(chat_id, "⏳ A request is already running. /cancel to stop it.")
        return not busy

    def _deliver(self, chat_id, st, user_id, text, metas):
        """Download every attachment and start one turn that references them all.
        The chat is already claimed (_claim); release it on every path that starts nothing."""
        try:
            self._deliver_claimed(chat_id, st, user_id, text, metas)
        except Exception:
            st.running = False
            raise

    def _deliver_claimed(self, chat_id, st, user_id, text, metas):
        paths, failed, too_big = [], 0, []
        for meta in metas:
            try:
                path = self._save_attachment(meta)
            except telegram.FileTooBig:
                too_big.append(os.path.basename(meta[1] or "") or "attachment")
                path = None
            if path:
                paths.append(path)
            else:
                failed += 1
        if too_big:
            self.tg.send(chat_id, f"❌ Too big to download: {', '.join(too_big)}. Telegram lets "
                                  "bots download files only up to 20 MB. Put the file in the "
                                  "project folder and tell me its path instead.")
        if metas and not paths:
            st.running = False
            if failed > len(too_big):
                self.tg.send(chat_id, "❌ Couldn't download the attachment"
                                      + ("s." if len(metas) > 1 else "."))
            return
        if st.cancelled:                       # /cancel while the files were downloading
            st.running = False
            return
        prompt = text
        if paths:
            noun = "files" if len(paths) > 1 else "file"
            prompt = (text or f"Look at the attached {noun} and help with it.") + "\n\n" + \
                "\n".join(f"[Attached file saved at: {p}]" for p in paths)
            names = ", ".join(os.path.basename(p) for p in paths)
            note = f" ({failed} failed to download)" if failed else ""
            self.tg.send(chat_id, f"📎 Saved {len(paths)} {noun}{note}: {names} - "
                                  f"passing to {st.backend}.")
        self._spawn(chat_id, st, user_id, prompt)

    def _save_attachment(self, meta):
        file_id, filename = meta
        d = config.upload_dir()
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
        except OSError:
            return None
        _prune_uploads(d)
        # Windows: `?`, `|`, `:`... in a Telegram file name cannot be saved as they are
        name = oscompat.safe_filename(os.path.basename(filename or "")) or "attachment"
        path = os.path.join(d, name)
        stem, ext = os.path.splitext(name)
        n = 1
        while os.path.exists(path):                  # albums can repeat a file name
            path = os.path.join(d, f"{stem}-{n}{ext}")
            n += 1
        return path if self.tg.download(file_id, path) else None

    def _spawn(self, chat_id, st, user_id, text):
        # Pro: stop a detached background task (one live process per session) and
        # drop a pending auto-continue (a fresh prompt supersedes it).
        self.hooks.emit("before_prompt", self, chat_id, st)
        backend = backends.get(st.backend)
        prompt = backend.translate(text, st)
        cwd, session, gen = st.cwd, st.session, st.gen      # snapshot (avoid stale write)
        with self._run_lock:
            if not st.running:                 # direct call (Pro auto-continue), not claimed
                st.cancelled = False
            st.running = True
        self.persist.inflight_set(chat_id, text, backend=backend.name, cwd=cwd)
        st.journal = lambda **fields: self.persist.inflight_update(chat_id, **fields)
        if getattr(self.cfg, "progress", "card") != "card":      # the card says it instead
            self.tg.send(chat_id, f"🤔 thinking… ({st.backend}; streaming; /cancel to stop)")
        threading.Thread(target=self._work,
                         args=(chat_id, st, user_id, prompt, text, backend, cwd, session, gen),
                         daemon=True).start()

    def _work(self, chat_id, st, user_id, prompt, orig_text, backend, cwd, session, gen):
        try:
            new_session, err = run_stream(self.tg, self.cfg, backend, prompt, cwd,
                                          session, chat_id, st,
                                          runner_cls=self.hooks.runner_cls)
            if st.gen == gen:                        # context unchanged since spawn
                st.session = new_session
                self.persist.save_chat(chat_id, st)
            self.audit(event="prompt", backend=backend.name, user_id=user_id,
                       cwd=cwd, prompt=redact.redact(orig_text)[:200], cancelled=st.cancelled,
                       error=(err or "")[:200])
            if err and not st.cancelled:
                self.tg.send(chat_id, err)
            if st.limit_hit and not st.cancelled and st.gen == gen and \
                    not self.hooks.emit("limit_hit", self, chat_id, st, orig_text):
                self._limit_notice(chat_id, st)
            if st.auth_failed and not st.cancelled and \
                    not self.hooks.emit("auth_failed", self, chat_id, st):
                self._login_notice(chat_id, st)
        except Exception as e:           # never let the worker die silently
            logger.exception("request in chat %s failed", chat_id)
            self.audit(event="prompt_error", backend=backend.name, error=str(e)[:300])
            try:
                self.tg.send(chat_id, f"❌ Request failed: {e}")
            except Exception:  # noqa: BLE001 - the error is already in the audit log
                pass
        finally:
            st.proc = None
            st.running = False
            st.cancelled = False
            st.journal = None
            self.persist.inflight_clear(chat_id)
