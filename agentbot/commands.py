"""Command and callback handlers of the App (/start, /claude, /new, /cancel, buttons...)."""

import os
import threading
import time

from . import approvals, backends, diag, hooks, keyboard, navigation, pro_download, secretsend, ui, wizard
from .menus import HELP

DOUBLE_TAP_SEC = 1.5
_PRO_DOWNLOAD = threading.Lock()     # one /license download at a time


class CommandsMixin:
    """Commands, inline buttons and the project/agent choice. Mixed into App."""

    def _send_diag(self, chat_id):
        def work():
            try:
                self.tg.send(chat_id, diag.report(self))
                self.tg.send_markup(chat_id, "Anything else?",
                                    {"inline_keyboard": [[ui._btn("🏠 Menu", "h:home")]]})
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
        if pro_download.installed():
            self._license_activate(chat_id)
            return
        # the download (up to pro_download.MAX_SIZE) runs in the background: the polling
        # thread must stay free for Stop, Allow/Deny and messages meanwhile
        if not _PRO_DOWNLOAD.acquire(blocking=False):
            self.tg.send(chat_id, "⏳ Pro is already being downloaded. I'll tell you when "
                                  "it is done.")
            return
        self.tg.send(chat_id, "⬇️ Downloading Pro... This can take a few minutes; the bot "
                              "keeps working meanwhile.")

        def work():
            try:
                try:
                    version = pro_download.install(arg, self.cfg.license_server,
                                                   self.cfg.pro_dir)
                except pro_download.DownloadError as e:
                    self.tg.send(chat_id, f"❌ Could not download Pro: {e}. The key is "
                                          "saved; send /license <key> again later.")
                    return
                except Exception as e:  # noqa: BLE001 - disk full, damaged archive...
                    self.tg.send(chat_id, f"❌ Could not install Pro: {e or type(e).__name__}"
                                          ". The key is saved; send /license <key> again "
                                          "later.")
                    return
                self.audit(event="pro_downloaded", version=version)
                self._license_activate(chat_id)
            except Exception as e:  # noqa: BLE001 - always answer the owner
                self.tg.send(chat_id, f"⚠️ /license failed: {e}")
            finally:
                _PRO_DOWNLOAD.release()
        try:
            threading.Thread(target=work, daemon=True, name="pro-download").start()
        except RuntimeError as e:          # cannot start a thread: say so, free the lock
            _PRO_DOWNLOAD.release()
            self.tg.send(chat_id, f"⚠️ /license failed: {e}")

    def _license_activate(self, chat_id):
        """Turn Pro on after the key is saved and the package is there; always answers."""
        try:
            on = hooks.load_pro(self)
            if on:
                self.apply_edition()
        except Exception as e:  # noqa: BLE001
            self.tg.send(chat_id, f"❌ Pro could not be turned on: {e}")
            return
        if on:
            self.tg.send(chat_id, "✅ Pro is on. " + getattr(self, "pro_status", ""))
        elif getattr(self, "pro_status", ""):
            self.tg.send(chat_id, f"❌ {self.pro_status}")
        else:
            self.tg.send(chat_id, "Key saved, but the Pro package is not installed next to "
                                  "the bot (KICKAGENTS_PRO_PATH or ./pro).")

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

    def _select_backend_for_project(self, chat_id, st, backend_name, quiet=False):
        self._cancel_running(st)
        st.active = False
        st.backend = backend_name
        st.backend_chosen = True
        st.pending_action = ""
        st.session = None
        st.gen += 1
        self.set_menu_for(chat_id, st)
        self.persist.save_chat(chat_id, st)
        if not quiet:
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

    def _start_setup(self, chat_id, st, projects_only=False):
        """/setup and "Add or remove projects": run the wizard again. A running task is not
        stopped behind the owner's back: they let it finish or stop it, then come back.
        `projects_only` opens just the project picker once an agent is configured; on the
        first run (no agent yet, or setup not finished) it is the full wizard.
        True if the wizard started."""
        if st.running:
            self.tg.send_markup(
                chat_id, "⏳ A task is still running in this chat. Let it finish or stop "
                "it, then open the setup again (➕ Add or remove projects or /setup).",
                {"inline_keyboard": [[{"text": "⏹ Stop the task", "callback_data": "h:cancel"}]]})
            return False
        wiz = self.wiz()
        configured = bool(self.cfg.default_backend or st.backend_chosen)
        st.active = False
        wiz.start(chat_id, projects_only=projects_only and configured
                  and not wiz.setup_pending())
        return True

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
            self._start_setup(chat_id, st)
        elif cmd == "/diag":
            self._send_diag(chat_id)
        elif cmd == "/license":                      # Pro inactive (Pro has its own)
            self._license_command(chat_id, arg)
        elif cmd in ("/start", "/menu"):
            self.set_menu_for(chat_id, st)
            keyboard.ensure(self, chat_id, st, force=cmd == "/start")
            ui.send(self, chat_id, st, "home")
        elif cmd == "/help":
            self.set_menu_for(chat_id, st)
            self.tg.send_markup(chat_id, self._help_text(),
                                {"inline_keyboard": [[ui._btn("🏠 Menu", "h:home")]]})
        elif cmd in ("/project", "/projects"):
            ui.send(self, chat_id, st, "prj")
        elif cmd in ("/claude", "/cursor", "/codex"):
            if not self._agent_allowed(chat_id, st, cmd[1:]):
                return True
            if self.cfg.projects:
                # same as the 🤖 button on the panel: switch, then show the panel (the old
                # message with small new/resume buttons looked like another product)
                self._select_backend_for_project(chat_id, st, cmd[1:], quiet=True)
                ui.send(self, chat_id, st, "home",
                        f"🤖 Agent: {ui.AGENT_LABELS.get(cmd[1:], cmd[1:].capitalize())}")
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
                self._cancel_running(st)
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
    # Core buttons, routed before Pro's (hooks.callbacks) ...
    _CORE_BUTTONS = (("wz:", "_cb_wizard"),                  # setup wizard
                     (ui.PREFIX, "_cb_home"),                # home panel
                     ("ap:", "_cb_approval"),                # Allow / Deny a tool call
                     (secretsend.PREFIX, "_cb_secret"),      # send a secret file unmasked
                     ("ab:", "_allow_blocked"),              # Cursor/Codex: allow + continue
                     ("r:stop:", "_cb_stop"))                # Stop on a progress card
    # ... and the older project / agent pickers, after them
    _PICKER_BUTTONS = (("prj:", "_cb_project"), ("act:", "_cb_project_action"),
                       ("bck:", "_cb_agent"))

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
        if self._double_tap(cbq, st, data):
            self.tg.answer_cbq(cbq_id)                        # a double tap: act once
            return
        for prefix, name in self._CORE_BUTTONS:
            if data.startswith(prefix):
                getattr(self, name)(cbq, chat_id, st, data)
                return
        for prefix, fn in self.hooks.callbacks.items():      # Pro buttons
            if data.startswith(prefix):
                fn(self, cbq, chat_id, st, data)
                return
        for prefix, name in self._PICKER_BUTTONS:
            if data.startswith(prefix):
                getattr(self, name)(cbq, chat_id, st, data)
                return
        self.tg.answer_cbq(cbq_id)

    @staticmethod
    def _double_tap(cbq, st, data):
        """True for the second tap of the same button within DOUBLE_TAP_SEC."""
        message_id = (cbq.get("message") or {}).get("message_id")
        now = time.monotonic()
        last = st.last_tap
        st.last_tap = (message_id, data, now)
        return bool(last) and last[:2] == (message_id, data) and now - last[2] < DOUBLE_TAP_SEC

    def _cb_wizard(self, cbq, chat_id, st, data):
        self.wiz().on_callback(cbq, chat_id, data)

    def _cb_home(self, cbq, chat_id, st, data):
        ui.on_callback(self, cbq, chat_id, st, data)

    def _cb_approval(self, cbq, chat_id, st, data):
        if approvals.BROKER is not None:
            approvals.BROKER.on_callback(cbq, chat_id, data)
        else:
            self.tg.answer_cbq(cbq.get("id"), "This request has already been answered")

    def _cb_secret(self, cbq, chat_id, st, data):
        secretsend.on_callback(self, cbq, chat_id, data)

    def _cb_stop(self, cbq, chat_id, st, data):
        token = getattr(st, "run_token", "")
        if st.running and token and data == f"r:stop:{token}":
            self._cancel_running(st)
            self.hooks.emit("cancel", self, chat_id, st)
            self.tg.answer_cbq(cbq.get("id"), "Stopping…")
        else:
            self.tg.answer_cbq(cbq.get("id"), "This task has already ended")

    def _cb_project(self, cbq, chat_id, st, data):
        cbq_id = cbq.get("id")
        real = st.nav_map.get(data[4:])
        if not (real and os.path.isdir(real) and navigation.is_allowed_path(self.cfg, real)):
            self.tg.answer_cbq(cbq_id, "This menu is outdated")    # from before a restart
            ui.show(self, cbq, chat_id, st, "prj")
            return
        self._cancel_running(st)
        navigation.enter_dir(st, real)
        self.set_menu_for(chat_id, st)
        self.persist.save_chat(chat_id, st)
        project = navigation.project_for_path(self.cfg, real)
        self.tg.answer_cbq(cbq_id, project.name if project else "Project selected")
        text, markup = self._project_actions_payload(st)
        if not self._edit_callback_message(cbq, text, markup):
            self._send_project_actions(chat_id, st)

    def _cb_project_action(self, cbq, chat_id, st, data):
        action = data[4:]
        self.tg.answer_cbq(cbq.get("id"))
        if action == "new":
            self._edit_callback_message(
                cbq, self._project_action_selected_text(st, "▶️ New selected"))
            self._start_new_action(chat_id, st)
        elif action == "resume":
            self._edit_callback_message(
                cbq, self._project_action_selected_text(st, "▶️ Resume selected"))
            self._start_resume_action(chat_id, st)

    def _cb_agent(self, cbq, chat_id, st, data):
        cbq_id = cbq.get("id")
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
        if not self.run_pending_prompt(chat_id, st):
            self._continue_pending_action(chat_id, st)

    def _allow_blocked(self, cbq, chat_id, st, data):
        cbq_id = cbq.get("id")
        _, key, choice = (data.split(":") + ["", ""])[:3]
        actions = list(st.blocked_actions)
        msg_text = (cbq.get("message") or {}).get("text") or "🔐"
        # the key is `<gen>.<random>` of the latest offer: an earlier offer, a button from
        # before a restart or a changed context (gen) are all expired
        if not key or key != st.blocked_key or key.split(".")[0] != str(st.gen) or not actions:
            self.tg.answer_cbq(cbq_id, "This request has expired")
            self._edit_callback_message(cbq, msg_text + "\n\n(expired)")
            return
        if choice != "y":
            st.blocked_actions = []
            self.tg.answer_cbq(cbq_id, "Skipped")
            self._edit_callback_message(cbq, msg_text.split("\n\nAllow and continue")[0]
                                        + "\n\n❌ Skipped")
            return
        if not self._claim(chat_id, st):
            self.tg.answer_cbq(cbq_id, "A task is running: try again when it ends")
            return
        st.blocked_actions = []
        st.allow_all_once = True
        self.tg.answer_cbq(cbq_id, "Allowed: continuing")
        self._edit_callback_message(cbq, msg_text.split("\n\nAllow and continue")[0]
                                    + "\n\n✅ Allowed: continuing")
        prompt = ("The owner approved the actions that were not allowed before:\n"
                  + "\n".join(f"- {a}" for a in actions)
                  + "\nRun them now and continue the task.")
        user_id = (cbq.get("from") or {}).get("id")
        threading.Thread(target=self._deliver, args=(chat_id, st, user_id, prompt, []),
                         daemon=True).start()

    def _edit_callback_message(self, cbq, text, markup=None, html=False):
        msg = cbq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")
        if chat_id and message_id:
            if html:
                return self.tg.edit_message(chat_id, message_id, text, markup, html=True)
            return self.tg.edit_message(chat_id, message_id, text, markup)
        return False

    def _help_text(self):
        if not self.hooks.help_lines:
            return HELP + ("\n\n🔒 Free edition. Pro: background tasks, auto-continue, "
                           "login from the phone, all agents, model picker, session history.")
        return HELP + "\n\n**Pro**\n" + "\n".join(self.hooks.help_lines)

    def _agent_allowed(self, chat_id, st, name, quiet=False):
        """Free edition: one agent per chat, the configured default or the first one
        picked. Switching to another agent is Pro. `quiet`: only answer, send nothing."""
        current = self.cfg.default_backend or (st.backend if st.backend_chosen else "")
        if not current or name == current or self.hooks.allows("agents", 2):
            return True
        if quiet:
            return False
        self.tg.send(chat_id, f"🔒 The free edition uses one agent: {current.capitalize()}. "
                              "Switching agents is Pro. To use another agent for good, set "
                              f"TG_AGENT_DEFAULT_AGENT={name} and restart the bot.")
        return False
