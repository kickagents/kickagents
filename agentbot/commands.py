"""Command and callback handlers of the App (/start, /claude, /new, /cancel, buttons...)."""

import os
import signal
import threading

from . import backends, diag, hooks, navigation, pro_download, wizard
from .menus import HELP


class CommandsMixin:
    """Commands, inline buttons and the project/agent choice. Mixed into App."""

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

    def _help_text(self):
        if not self.hooks.help_lines:
            return HELP + "\n\n🔒 Free edition. Pro: background tasks, auto-continue, " \
                          "login from the phone, all agents, model picker, session history."
        return HELP + "\n\n**Pro**\n" + "\n".join(self.hooks.help_lines)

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
