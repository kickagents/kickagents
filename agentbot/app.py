"""Application: menus, command/callback routing, worker orchestration, poll loop."""

import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

from . import backends, diag, hooks, navigation, pro_download, render, wizard
from .agent import run_stream
from .config import FREE_NAVIGATION_WARNING, Config, scrub_secret_env
from .persist import Persist
from .state import Store
from .telegram import Telegram

HELP = (
    "🤖 **Coding agents over Telegram**\n\n"
    "Choose a project, then start a new request or resume a session.\n\n"
    "**Navigation**\n"
    "/project - choose project\n\n"
    "**Agent**\n"
    "/new - start a new conversation\n"
    "/claude, /cursor, /codex - pick the agent\n"
    "/cancel - stop the running request\n"
    "/stop - deactivate the current agent\n"
    "/whoami - status\n"
    "/setup - pick the agent and project folders again\n"
    "/diag - setup report for troubleshooting\n"
    "/license - Pro key: show or set\n"
    "/help - show this help"
)

DEFAULT_MENU_ORDER = (
    "project", "new", "resume", "cancel", "bg", "login", "stop", "model", "limits", "whoami",
    "help", "setup", "diag", "cd", "pwd", "ls", "cat", "claude", "cursor", "codex",
)

MENU_DESCRIPTIONS = {
    "project": "Choose a project",
    "new": "Start a new conversation",
    "resume": "Resume a past session",
    "cancel": "Interrupt the running request",
    "bg": "Background task: status / stop",
    "login": "Re-authenticate the agent CLI",
    "stop": "Deactivate the current agent",
    "model": "Pick model and effort",
    "limits": "Usage / limits",
    "whoami": "Status",
    "help": "Help",
    "setup": "Pick agent and folders",
    "diag": "Setup report",
    "cd": "Change project/folder",
    "pwd": "Where am I now",
    "ls": "Browse files and folders",
    "cat": "Show file contents",
    "claude": "Switch to Claude",
    "cursor": "Switch to Cursor",
    "codex": "Switch to Codex",
}


# Commands implemented by Pro: shown only when Pro registered them.
PRO_MENU_COMMANDS = {"bg", "login", "continue", "model", "resume", "limits",
                     "cd", "pwd", "ls", "cat"}


def _command_menu(cfg, pro_commands=()):
    order = cfg.menu_commands or DEFAULT_MENU_ORDER
    return [{"command": cmd, "description": MENU_DESCRIPTIONS[cmd]} for cmd in order
            if cmd not in PRO_MENU_COMMANDS or "/" + cmd in pro_commands]


def _fmt_eta(epoch):
    """'in 2h 3m (at 19:40)' for a future epoch, else 'now (was 19:40)'."""
    if not epoch:
        return "shortly"
    local = datetime.fromtimestamp(epoch).strftime("%H:%M")
    rel = epoch - time.time()
    if rel <= 0:
        return f"now (was {local})"
    h, m = int(rel // 3600), int((rel % 3600) // 60)
    span = f"{h}h {m}m" if h else f"{m}m"
    return f"in {span} (at {local})"


ALBUM_WINDOW_SEC = 1.5      # Telegram delivers an album as separate messages
SPLIT_MIN_LEN = 3500        # clients split text over 4096 chars into several messages
SPLIT_WINDOW_SEC = 2.0      # ...which arrive back to back; wait this long for the rest


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tg = Telegram(cfg)
        self.store = Store(cfg.start_dir, cfg.default_backend)
        self.persist = Persist(cfg.log_path + ".state.json")
        self.persist.restore(self.store)
        self._albums = {}                   # (chat_id, media_group_id) -> pending album
        self._albums_lock = threading.Lock()
        self._run_lock = threading.Lock()       # one request per chat: see _claim
        self._bursts = {}                   # chat_id -> long text split by Telegram
        self.hooks = hooks.Hooks()          # free edition until Pro registers itself
        self.started_at = time.time()
        self._wizard = wizard.Wizard(self)
        self._project_notice = ""
        hooks.load_pro(self)
        self.tg.text_transforms = self.hooks.text_transforms
        self._limit_free_navigation()
        self._limit_projects()              # before restoring state: trims the boundary
        self._normalize_restored_state()

    def wiz(self):
        """The setup wizard (created lazily so test doubles built with __new__ work)."""
        w = getattr(self, "_wizard", None)
        if w is None:
            w = self._wizard = wizard.Wizard(self)
        return w

    def _send_diag(self, chat_id):
        def work():
            try:
                self.tg.send(chat_id, diag.report(self))
            except Exception as e:  # noqa: BLE001
                self.tg.send(chat_id, f"⚠️ /diag failed: {e}")
        threading.Thread(target=work, daemon=True, name="diag").start()

    def _license_command(self, chat_id, arg):
        """Free edition: store a Pro key and try to activate Pro. The core never checks
        the key itself; `kickagents_pro` does, in `activate`."""
        status = getattr(self, "pro_status", "")
        if not arg.strip():
            wizard.send_pro_offer(self, chat_id, "🔓 Free edition."
                                  + (f" ({status})" if status else ""))
            return
        path = self.cfg.license_file or os.path.expanduser("~/.kickagents/license.key")
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(arg.strip() + "\n")
        except OSError as e:
            self.tg.send(chat_id, f"⚠️ Cannot save the key: {e}")
            return
        if not pro_download.installed():
            self.tg.send(chat_id, "⬇️ Downloading Pro...")
            try:
                version = pro_download.install(arg, self.cfg.license_server,
                                               self.cfg.pro_dir)
                self.audit(event="pro_downloaded", version=version)
            except pro_download.DownloadError as e:
                self.tg.send(chat_id, f"❌ Could not download Pro: {e}. The key is saved; "
                                      "send /license <key> again later.")
                return
        if hooks.load_pro(self):
            self.apply_edition()
            self.tg.send(chat_id, "✅ Pro is on. " + getattr(self, "pro_status", ""))
        elif getattr(self, "pro_status", ""):
            self.tg.send(chat_id, f"❌ {self.pro_status}")
        else:
            self.tg.send(chat_id, "Key saved, but the Pro package is not installed next to "
                                  "the bot (KICKAGENTS_PRO_PATH or ./pro).")

    def apply_edition(self):
        """Re-apply edition-dependent state after Pro turned on or off at runtime."""
        self.tg.text_transforms = self.hooks.text_transforms
        full = getattr(self, "_full_projects", None)
        if full and len(full) > len(self.cfg.projects):
            self.cfg = dataclasses.replace(self.cfg, projects=full)
        self._project_notice = ""
        self._limit_projects()
        for cid in self.cfg.allowed_ids:
            self.set_menu_for(cid, self.store.get(cid))

    # -- audit --
    def audit(self, **kw):
        kw["ts"] = datetime.now(timezone.utc).isoformat()
        line = json.dumps(kw, ensure_ascii=False)
        try:
            fd = os.open(self.cfg.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # -- menus --
    def set_menu_for(self, chat_id, st):
        menu = _command_menu(self.cfg, self.hooks.commands)
        if st.active:
            extras = backends.get(st.backend).menu_extras(st.cwd, st)
            if not self.cfg.menu_commands:
                menu += extras
        self.tg.set_menu(chat_id, menu)

    def _cancel_running(self, st):
        """Stop an in-flight agent (used when context changes: /cd, /reset, switch)."""
        if st.running:
            st.cancelled = True
            p = st.proc
            if p and p.poll() is None:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    def _normalize_restored_state(self):
        for chat_id, st in self.store.items():
            self._apply_default_backend(st)
            if "/model" not in self.hooks.commands:          # model choice is Pro
                for name in ("claude", "cursor", "codex"):
                    st.set_model(name, "")
                    st.set_effort(name, "")
            if not os.path.isdir(st.cwd) or not navigation.is_allowed_path(self.cfg, st.cwd):
                st.cwd = self.cfg.start_dir
                st.active = False
                st.session = None
                st.gen += 1
                self.persist.save_chat(chat_id, st)

    def _apply_default_backend(self, st):
        if self.cfg.default_backend and not st.backend_chosen:
            st.backend = self.cfg.default_backend
            st.backend_chosen = True

    def _ensure_allowed_state(self, chat_id, st):
        self._apply_default_backend(st)
        if os.path.isdir(st.cwd) and navigation.is_allowed_path(self.cfg, st.cwd):
            return
        self._cancel_running(st)
        st.cwd = self.cfg.start_dir
        st.active = False
        st.session = None
        st.gen += 1
        self.persist.save_chat(chat_id, st)

    # -- activation --
    def _activate(self, chat_id, st, backend_name):
        self._cancel_running(st)
        st.active = True
        st.backend = backend_name
        st.backend_chosen = True
        st.pending_action = ""
        st.session = None
        st.gen += 1
        st.skillmap = {}
        self.set_menu_for(chat_id, st)         # menu_extras() populates st.skillmap
        self.persist.save_chat(chat_id, st)
        b = backends.get(backend_name)
        extra = f" {len(st.skillmap)} skills - tap /." if st.skillmap else ""
        self.tg.send(chat_id, f"{b.color} {backend_name.capitalize()} activated in:\n"
                              f"{st.cwd}\n\nType a task.{extra}\n"
                              "/new - new conversation · /cancel - interrupt")

    def _select_backend_for_project(self, chat_id, st, backend_name):
        self._cancel_running(st)
        st.active = False
        st.backend = backend_name
        st.backend_chosen = True
        st.pending_action = ""
        st.session = None
        st.gen += 1
        self.set_menu_for(chat_id, st)
        self.persist.save_chat(chat_id, st)
        self._send_project_actions(chat_id, st)

    def _project_actions_payload(self, st, intro=""):
        project = navigation.project_for_path(self.cfg, st.cwd)
        title = project.name if project else os.path.basename(st.cwd) or st.cwd
        if self.cfg.default_backend or st.backend_chosen:
            agent = f"{st.backend.capitalize()}"
        else:
            agent = "choose once when needed"
        buttons = [{"text": "new", "callback_data": "act:new"}]
        if "/resume" in self.hooks.commands:                 # session history is Pro
            buttons.append({"text": "resume", "callback_data": "act:resume"})
        rows = [buttons]
        text = f"📁 {title}\n{st.cwd}\n\nAgent: {agent}"
        if intro:
            text = f"{intro}\n\n{text}"
        return text, {"inline_keyboard": rows}

    def _send_project_actions(self, chat_id, st, intro=""):
        text, markup = self._project_actions_payload(st, intro)
        self.tg.send_markup(chat_id, text, markup)

    def _project_action_selected_text(self, st, action):
        project = navigation.project_for_path(self.cfg, st.cwd)
        title = project.name if project else os.path.basename(st.cwd) or st.cwd
        if self.cfg.default_backend or st.backend_chosen:
            agent = f"{st.backend.capitalize()}"
        else:
            agent = "choose once when needed"
        return f"{action}\n📁 {title}\n{st.cwd}\nAgent: {agent}"

    def _send_inactive_hint(self, chat_id, st):
        if self.cfg.projects:
            if navigation.project_for_path(self.cfg, st.cwd):
                self._send_project_actions(
                    chat_id, st,
                    "ℹ️ No agent active for the selected project. "
                    "Tap new or resume, then send the task again.",
                )
            else:
                self.tg.send(chat_id, "ℹ️ No agent active. Use /project and pick a project.")
        else:
            self.tg.send(chat_id, "ℹ️ No agent active. Use /claude, /cursor or /codex "
                                  "to start in the current directory.")

    def _ensure_backend_choice(self, chat_id, st, pending_action):
        self._apply_default_backend(st)
        if st.backend_chosen:
            return True
        st.pending_action = pending_action
        rows = [[{"text": "Claude", "callback_data": "bck:claude"},
                 {"text": "Cursor", "callback_data": "bck:cursor"},
                 {"text": "Codex", "callback_data": "bck:codex"}]]
        self.tg.send_markup(chat_id, "Choose the agent for this bot session:",
                            {"inline_keyboard": rows})
        return False

    def _start_new_action(self, chat_id, st):
        if not self._ensure_backend_choice(chat_id, st, "new"):
            return
        self._activate(chat_id, st, st.backend)

    def _start_resume_action(self, chat_id, st, arg=""):
        resume = self.hooks.commands.get("/resume")          # session history is Pro
        if resume is None:
            self._start_new_action(chat_id, st)
            return
        if not self._ensure_backend_choice(chat_id, st, "resume"):
            return
        st.active = True
        st.session = None
        st.gen += 1
        self.set_menu_for(chat_id, st)
        self.persist.save_chat(chat_id, st)
        resume(self, chat_id, st, arg)

    def _continue_pending_action(self, chat_id, st):
        action = st.pending_action
        st.pending_action = ""
        if action == "new":
            self._start_new_action(chat_id, st)
        elif action == "resume":
            self._start_resume_action(chat_id, st)
        elif action in ("model", "limits") and "/" + action in self.hooks.commands:
            self.hooks.commands["/" + action](self, chat_id, st, "")
        else:
            self._send_project_actions(chat_id, st)

    # -- commands (returns True if handled) --
    def handle_command(self, chat_id, st, text):
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""

        pro_cmd = self.hooks.commands.get(cmd)
        if pro_cmd is not None:
            pro_cmd(self, chat_id, st, arg)
            return True
        if cmd == "/setup":
            self._cancel_running(st)
            st.active = False
            self.wiz().start(chat_id)
        elif cmd == "/diag":
            self._send_diag(chat_id)
        elif cmd == "/license":                      # Pro inactive (Pro has its own)
            self._license_command(chat_id, arg)
        elif cmd in ("/start", "/help"):
            self.set_menu_for(chat_id, st)
            self.tg.send(chat_id, self._help_text())
        elif cmd in ("/project", "/projects"):
            navigation.send_projects(self.tg, self.cfg, st, chat_id)
        elif cmd in ("/claude", "/cursor", "/codex"):
            if not self._agent_allowed(chat_id, st, cmd[1:]):
                return True
            if self.cfg.projects:
                self._select_backend_for_project(chat_id, st, cmd[1:])
            else:
                self._activate(chat_id, st, cmd[1:])
        elif cmd == "/stop":
            st.active = False
            self.set_menu_for(chat_id, st)
            self.persist.save_chat(chat_id, st)
            self.tg.send(chat_id, f"⚪ {st.backend.capitalize()} deactivated.")
        elif cmd in ("/reset", "/new"):
            if st.active:
                self._cancel_running(st)
                st.session = None
                st.gen += 1
                self.persist.save_chat(chat_id, st)
                self.tg.send(chat_id, "🧹 New conversation - previous context cleared.")
            else:
                self._start_new_action(chat_id, st)
        elif cmd in ("/cancel", "/esc"):
            did = False
            if st.running:
                st.cancelled = True
                p = st.proc
                if p and p.poll() is None:
                    try:
                        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                self.tg.send(chat_id, "🛑 Interrupted the current request.")
                did = True
            if self.hooks.emit("cancel", self, chat_id, st):
                did = True
            if not did:
                self.tg.send(chat_id, "Nothing is running.")
        elif cmd == "/whoami":
            backend = backends.get(st.backend)
            model = st.model_for(st.backend) or "(default)"
            effort = backend.effort_label(self.cfg, st, model)
            self.tg.send(chat_id,
                         f"chat_id: {chat_id}\ndirectory: {st.cwd}\n"
                         f"backend: {st.backend} ({'🟢 active' if st.active else '⚪ off'})\n"
                         f"model: {model}\neffort: {effort}\n"
                         f"session: {st.session or '(new)'}")
        else:
            return False
        return True

    # -- callbacks --
    def handle_callback(self, cbq):
        cbq_id = cbq.get("id")
        user_id = cbq.get("from", {}).get("id")
        chat_id = cbq.get("message", {}).get("chat", {}).get("id")
        data = cbq.get("data", "")
        if user_id not in self.cfg.allowed_ids:
            self.tg.answer_cbq(cbq_id)
            return
        st = self.store.get(chat_id)
        self._ensure_allowed_state(chat_id, st)
        if data.startswith("wz:"):                            # setup wizard
            self.wiz().on_callback(cbq, chat_id, data)
            return
        for prefix, fn in self.hooks.callbacks.items():      # Pro buttons
            if data.startswith(prefix):
                fn(self, cbq, chat_id, st, data)
                return
        if data.startswith("prj:"):
            real = st.nav_map.get(data[4:])
            if real and os.path.isdir(real) and navigation.is_allowed_path(self.cfg, real):
                self._cancel_running(st)
                navigation.enter_dir(st, real)
                self.set_menu_for(chat_id, st)
                self.persist.save_chat(chat_id, st)
                project = navigation.project_for_path(self.cfg, real)
                self.tg.answer_cbq(cbq_id, project.name if project else "Project selected")
                text, markup = self._project_actions_payload(st)
                if not self._edit_callback_message(cbq, text, markup):
                    self._send_project_actions(chat_id, st)
            else:
                self.tg.answer_cbq(cbq_id, "Project is not available")
        elif data.startswith("act:"):
            action = data[4:]
            self.tg.answer_cbq(cbq_id)
            if action == "new":
                self._edit_callback_message(
                    cbq, self._project_action_selected_text(st, "▶️ New selected")
                )
                self._start_new_action(chat_id, st)
            elif action == "resume":
                self._edit_callback_message(
                    cbq, self._project_action_selected_text(st, "▶️ Resume selected")
                )
                self._start_resume_action(chat_id, st)
        elif data.startswith("bck:"):
            backend_name = data[4:]
            if backend_name not in ("claude", "cursor", "codex"):
                self.tg.answer_cbq(cbq_id, "Agent is not available")
                return
            if not self._agent_allowed(chat_id, st, backend_name):
                self.tg.answer_cbq(cbq_id, "Switching agents is Pro")
                return
            st.backend = backend_name
            st.backend_chosen = True
            self.persist.save_chat(chat_id, st)
            self.tg.answer_cbq(cbq_id, f"Agent: {backend_name.capitalize()}")
            self._edit_callback_message(cbq, f"Agent: {backend_name.capitalize()}")
            self._continue_pending_action(chat_id, st)
        else:
            self.tg.answer_cbq(cbq_id)

    def _edit_callback_message(self, cbq, text, markup=None):
        msg = cbq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")
        if chat_id and message_id:
            return self.tg.edit_message(chat_id, message_id, text, markup)
        return False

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
        if not st.active:
            self._send_inactive_hint(chat_id, st)
            return
        if not text and att_meta is None:
            self.tg.send(chat_id, "Send text, or a file/photo, to the agent.")
            return
        if not self._claim(chat_id, st):
            return
        self._deliver(chat_id, st, user_id, text, [att_meta] if att_meta else [])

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
        if not st.active:
            self._send_inactive_hint(chat_id, st)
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
        if not st.active:
            self._send_inactive_hint(chat_id, st)
            return
        if not self._claim(chat_id, st):
            return
        self._deliver(chat_id, st, alb["user_id"], alb["text"], alb["metas"])

    def _claim(self, chat_id, st):
        """Mark the chat busy in one step, before slow work (downloads). The poll loop and the
        album/long-message timers can reach this at the same time; without the lock both could
        start an agent on the same session. Returns False (and says so) if a request runs."""
        with self._run_lock:
            if st.running:
                busy = True
            else:
                busy = False
                st.running = True
                st.cancelled = False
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
        paths, failed = [], 0
        for meta in metas:
            path = self._save_attachment(meta)
            if path:
                paths.append(path)
            else:
                failed += 1
        if metas and not paths:
            st.running = False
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
        d = os.path.expanduser("~/.telegram-agent-bot-files")
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            return None
        name = os.path.basename(filename) or "attachment"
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
        self.persist.inflight_set(chat_id, text)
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
                       cwd=cwd, prompt=orig_text[:200], cancelled=st.cancelled,
                       error=(err or "")[:200])
            if err and not st.cancelled:
                self.tg.send(chat_id, err)
            if st.limit_hit and not st.cancelled and st.gen == gen and \
                    not self.hooks.emit("limit_hit", self, chat_id, st, orig_text):
                self._limit_notice(chat_id, st)
            if st.auth_failed and not st.cancelled and \
                    not self.hooks.emit("auth_failed", self, chat_id, st):
                self._login_notice(chat_id, st)
        except Exception as e:  # noqa: BLE001 - never let the worker die silently
            self.audit(event="prompt_error", backend=backend.name, error=str(e)[:300])
            try:
                self.tg.send(chat_id, f"❌ Request failed: {e}")
            except Exception:
                pass
        finally:
            st.proc = None
            st.running = False
            st.cancelled = False
            self.persist.inflight_clear(chat_id)

    def _help_text(self):
        if not self.hooks.help_lines:
            return HELP + "\n\n🔒 Free edition. Pro: background tasks, auto-continue, " \
                          "login from the phone, all agents, model picker, session history."
        return HELP + "\n\n**Pro**\n" + "\n".join(self.hooks.help_lines)

    def _limit_notice(self, chat_id, st):
        """Free edition: say when to come back. Auto-continue at reset is Pro."""
        reset = st.limit_reset_epoch or 0.0
        when = f" It resets {_fmt_eta(reset)}." if reset and reset > time.time() else ""
        self.tg.send(chat_id, f"🛑 Usage limit reached.{when} Resend your request then.\n"
                              "(Pro continues automatically when the limit resets.)")

    def _login_notice(self, chat_id, st):
        """Free edition: log in on the computer. Logging in from the phone is Pro."""
        argv = backends.get(st.backend).login_argv(self.cfg)
        how = f": run `{' '.join(argv)}`" if argv else ""
        self.tg.send(chat_id, f"🔑 {st.backend.capitalize()} is not logged in. Log in on the "
                              f"computer{how}, then resend.\n(Pro lets you log in from the phone.)")

    def _startup_notices(self):
        for cid in self.cfg.allowed_ids:
            if not self.cfg.restrict_to_project:             # explicit opt-in: say so
                self.tg.send(cid, f"⚠️ {FREE_NAVIGATION_WARNING}")
            if getattr(self, "_project_notice", ""):
                self.tg.send(cid, self._project_notice)

    def _startup_setup(self):
        """Point the owner (or the person installing) at the next setup step."""
        if not self.cfg.allowed_ids:
            if self.cfg.setup_code:
                try:
                    me = self.tg.call("getMe", {}, timeout=15).get("result", {})
                    link = f"https://t.me/{me.get('username')}?start={self.cfg.setup_code}"
                except Exception:  # noqa: BLE001
                    link = f"send /start {self.cfg.setup_code} to your bot"
                print(f"[setup] Pair your Telegram account: {link}", flush=True)
            else:
                print("[setup] No owner: message the bot to see your user id.", flush=True)
            return
        if self.wiz().setup_pending():
            for cid in self.cfg.allowed_ids:
                self.wiz().start(cid)

    # -- edition limits (soft: answered by Pro via hooks.allows) --
    def _limit_free_navigation(self):
        """Free navigation over the whole disk is Pro. Free edition: fall back to the
        project allowlist, or refuse to start when there is none."""
        if self.cfg.restrict_to_project or self.hooks.allows("free_navigation", 1):
            return
        if not self.cfg.projects:
            sys.exit("[fatal] Free navigation is a Pro feature. Set TG_AGENT_PROJECTS to "
                     "the folders the bot may use.")
        self.cfg = dataclasses.replace(self.cfg, restrict_to_project=True)
        print("[info] Free navigation is a Pro feature; using TG_AGENT_PROJECTS.", flush=True)

    def _limit_projects(self):
        """Free edition: only the first FREE_LIMITS['projects'] configured projects."""
        n, cap = len(self.cfg.projects), hooks.FREE_LIMITS["projects"]
        self._full_projects = self.cfg.projects          # restored if Pro turns on later
        if n <= cap or self.hooks.allows("projects", n):
            return
        kept = self.cfg.projects[:cap]
        self.cfg = dataclasses.replace(self.cfg, projects=kept, start_dir=kept[0].path)
        names = ", ".join(p.name for p in kept)
        self._project_notice = (f"🔒 Free edition: using {cap} of {n} projects ({names}). "
                                "All projects come with Pro.")
        print(f"[info] {self._project_notice}", flush=True)

    def _agent_allowed(self, chat_id, st, name):
        """Free edition: one agent per chat, the configured default or the first one
        picked. Switching to another agent is Pro."""
        current = self.cfg.default_backend or (st.backend if st.backend_chosen else "")
        if not current or name == current or self.hooks.allows("agents", 2):
            return True
        self.tg.send(chat_id, f"🔒 The free edition uses one agent: {current.capitalize()}. "
                              "Switching agents is Pro. To use another agent for good, set "
                              f"TG_AGENT_DEFAULT_AGENT={name} and restart the bot.")
        return False

    # -- main loop --
    def run(self):
        for cid in self.cfg.allowed_ids:
            st = self.store.get(cid)
            self._ensure_allowed_state(cid, st)
            self.set_menu_for(cid, st)
        self.hooks.emit("startup", self)                     # Pro: re-arm auto-continue
        for chat_id, prompt in self.persist.pop_pending():   # restarted mid-request
            self.tg.send(chat_id, "⚠️ The bot restarted while your request was running "
                                  f"(“{prompt[:60]}”) - it didn't finish; please resend.")
        self._startup_notices()
        self._startup_setup()
        self.audit(event="startup", allowed_ids=sorted(self.cfg.allowed_ids))
        print(f"[ok] bot started ({self.hooks.edition} edition). whitelist={sorted(self.cfg.allowed_ids) or 'EMPTY'}",
              flush=True)
        offset = None
        while True:
            try:
                resp = self.tg.get_updates(offset)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] getUpdates: {e}", file=sys.stderr)
                time.sleep(3)
                continue
            if not resp.get("ok"):
                time.sleep(3)
                continue
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    if upd.get("callback_query"):
                        self.handle_callback(upd["callback_query"])
                    elif upd.get("message"):
                        self.handle_message(upd["message"])
                except Exception as e:  # noqa: BLE001
                    print(f"[error] update: {e}", file=sys.stderr)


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


def main():
    cfg = Config.from_env()
    scrub_secret_env()          # agents and their commands must not inherit the bot token
    App(cfg).run()
