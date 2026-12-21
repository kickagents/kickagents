"""Button-driven home panel: one message the bot edits in place (projects, agent, session,
settings, diagnostics, help, Pro). Typed commands keep working as shortcuts.

Every screen is a pure function of the app state that returns (text, markup), so it can be
redrawn at any time: after a restart, after a stale tap, in tests. Callback data uses the
`h:` namespace and stays well under Telegram's 64-byte limit; projects are referred to by
their index in the configured allowlist plus a short fingerprint of the path, never by the
path itself, so the buttons survive restarts and a changed list is detected.
"""

import dataclasses
import logging
import os
import zlib

from . import envfile, navigation, wizard

logger = logging.getLogger(__name__)

PREFIX = "h:"
MAX_CALLBACK_BYTES = 64
AGENT_LABELS = {name: label for name, label, _ in wizard.AGENTS}
# Pro commands the panel may open (each one sends its own message)
FAILED_TOAST = "⚠️ That did not work, try again"
PAGE_SIZE = 8                     # projects per page (Telegram guidance: short menus)
PRO_SHORTCUTS = (("model", "🧠 Model"), ("limits", "📊 Limits"), ("bg", "🌙 Background task"),
                 ("cd", "📂 Folders"), ("ls", "🗂 Files"))


def fingerprint(path):
    return format(zlib.crc32(path.encode("utf-8")) & 0xFFFF, "04x")


def _btn(text, data):
    assert len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES, data
    return {"text": text, "callback_data": data}


def _project_title(app, st):
    project = navigation.project_for_path(app.cfg, st.cwd)
    if project:
        return project.name
    return os.path.basename(st.cwd.rstrip("/")) or st.cwd


def _agent_name(app, st):
    if app.cfg.default_backend or st.backend_chosen:
        return AGENT_LABELS.get(st.backend, st.backend.capitalize())
    return ""


def home(app, st, note=""):
    """The home panel: where am I, what runs, and one tap to everything else."""
    agent = _agent_name(app, st)
    if st.running:
        status = "⏳ working on a task"
    elif st.active:
        status = "🟢 ready: send a task" + (" (continues the session)" if st.session else "")
    else:
        status = "⚪ idle: send a task to start"
    lines = ["🏠 kickagents"]
    if note:
        lines = [note, ""] + lines
    lines += [f"📁 {_project_title(app, st)}", f"🤖 {agent or 'agent not chosen yet'}", status]
    rows = []
    if st.running:
        rows.append([_btn("⏹ Stop the task", "h:cancel")])
    rows.append([_btn(f"📁 {_project_title(app, st)}", "h:prj"),
                 _btn(f"🤖 {agent or 'Agent'}", "h:agt")])
    if "/cd" in app.hooks.commands:
        rows.append([_btn("📂 Folders", "h:cmd:cd"), _btn("🗂 Files", "h:cmd:ls")])
    else:
        rows.append([_btn("📂 Folders 🔒", "h:pro")])
    resume = ("↩️ Resume", "h:res") if "/resume" in app.hooks.commands else ("↩️ Resume 🔒", "h:pro")
    rows.append([_btn("🆕 New session", "h:new"), _btn(*resume)])
    rows.append([_btn("⚙️ Settings", "h:set"), _btn("🩺 Diagnostics", "h:diag")])
    rows.append([_btn("❓ Help", "h:help")])
    return "\n".join(lines), {"inline_keyboard": rows}


def back_row():
    return [_btn("⬅️ Back", "h:home")]


def projects(app, st, note=""):
    current = navigation.project_for_path(app.cfg, st.cwd)
    items = list(enumerate(app.cfg.projects))
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = getattr(st, "ui_page", None)
    if page is None:                              # open on the page of the current project
        idx = next((i for i, p in items if current and p.path == current.path), 0)
        page = idx // PAGE_SIZE
    page = min(max(int(page), 0), pages - 1)
    rows = []
    for i, p in items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        mark = "✅ " if current and current.path == p.path else ""
        rows.append([_btn(mark + p.name, f"h:p:{i}:{fingerprint(p.path)}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("◀️", f"h:pg:{page - 1}"))
        nav.append(_btn(f"{page + 1} / {pages}", "h:prj"))
        if page < pages - 1:
            nav.append(_btn("▶️", f"h:pg:{page + 1}"))
        rows.append(nav)
    if getattr(app, "_project_notice", "") and app.hooks.edition == "free":
        rows.append([_btn("🔒 More projects with Pro", "h:pro")])
    if "/cd" in app.hooks.commands:
        rows.append([_btn("📂 Browse folders", "h:cmd:cd")])
    rows.append([_btn("➕ Add or remove projects", "h:setprj")])
    rows.append(back_row())
    text = "📁 Choose a project" if app.cfg.projects else "📁 No projects yet."
    if not app.cfg.restrict_to_project:
        text += "\n🧭 All folders are open: 📂 Browse folders goes anywhere."
    if note:
        text = f"{note}\n\n{text}"
    return text, {"inline_keyboard": rows}


def agents(app, st, note=""):
    found = {name for name, _, _ in wizard.find_agents(app.cfg)}
    current = st.backend if (app.cfg.default_backend or st.backend_chosen) else ""
    rows = []
    for name, label, _ in wizard.AGENTS:
        mark = "✅ " if name == current else ""
        tail = "" if name in found else " (not installed)"
        rows.append([_btn(f"{mark}{label}{tail}", f"h:a:{name}")])
    rows.append(back_row())
    text = "🤖 Choose the agent"
    if app.hooks.edition == "free":
        text += "\nThe free edition uses one agent; Pro switches between all of them."
    if note:
        text = f"{note}\n\n{text}"
    return text, {"inline_keyboard": rows}


def settings(app, st):
    rows = [[_btn("📁 Projects", "h:prj"), _btn("🤖 Agent", "h:agt")]]
    pro = [_btn(label, f"h:cmd:{cmd}") for cmd, label in PRO_SHORTCUTS[:3]
           if "/" + cmd in app.hooks.commands]
    for i in range(0, len(pro), 2):
        rows.append(pro[i:i + 2])
    free = not app.cfg.restrict_to_project
    rows.append([_btn(f"🧭 All folders: {'on' if free else 'off'}", "h:nav")])
    rows.append([_btn("⚡ Permissions: allow everything" if not app.cfg.approvals
                      else "🛡 Permissions: ask me", "h:perm")])
    rows.append([_btn("🔁 Run setup again", "h:setup")])
    rows.append([_btn("🔑 License" if app.hooks.edition == "pro" else "⭐ Pro", "h:pro")])
    rows.append(back_row())
    # Telegram sizes the buttons to the message: a two-line text made them so narrow that
    # "Permissions: ask me" was cut. The summary of the current choices widens it.
    names = ", ".join(p.name for p in app.cfg.projects) or "none yet"
    text = ("⚙️ Settings\n\n"
            f"📁 Projects: {names}\n"
            f"🤖 Agent: {_agent_name(app, st) or 'not chosen yet'}\n"
            f"🛡 Permissions: {'allow everything' if not app.cfg.approvals else 'ask me'}\n"
            f"🧭 Folders: {'every folder' if free else 'only your projects'}\n"
            f"⭐ Edition: {app.hooks.edition}")
    return text, {"inline_keyboard": rows}


def navigation_screen(app, st, note=""):
    """Projects only (safe default) or every folder (free navigation, Pro)."""
    free = not app.cfg.restrict_to_project
    names = ", ".join(p.name for p in app.cfg.projects) or "none yet"
    text = ("🧭 Where the agent may work\n\n"
            f"Now: {'every folder on this computer' if free else 'only your projects'}.\n"
            f"Projects: {names}\n\n"
            "• Projects only: the bot starts agents only in the folders you picked.\n"
            "• All folders: 📂 Folders and /cd go anywhere your user can, including "
            "/cd .. to go up. An agent started there can read and change files there.")
    if note:
        text = f"{note}\n\n{text}"
    if not app.hooks.allows("free_navigation", 1):
        rows = [[_btn("🧭 All folders 🔒 Pro", "h:pro")], back_row()]
    elif free:
        rows = [[_btn("📁 Projects only", "h:nav:off")], back_row()]
    else:
        rows = [[_btn("🧭 Open all folders", "h:nav:on")], back_row()]
    return text, {"inline_keyboard": rows}


def set_free_navigation(app, on):
    """Turn whole-disk navigation on or off now and save it to secrets.env."""
    path = app.cfg.secrets_path
    saved = False
    if path:
        try:
            envfile.set_vars(path, {"TG_AGENT_FREE_NAVIGATION": "1" if on else None,
                                    "TG_AGENT_RESTRICT_TO_PROJECT": None})
            saved = True
        except OSError as e:
            logger.warning("free navigation: cannot write %s: %s", path, e)
    app.cfg = dataclasses.replace(app.cfg, restrict_to_project=not on)
    for chat_id, st in app.store.items():
        if not on and not navigation.is_allowed_path(app.cfg, st.cwd):
            app._cancel_running(st)
            navigation.enter_dir(st, app.cfg.start_dir)     # back inside a project
            app.persist.save_chat(chat_id, st)
    app.audit(event="free_navigation", on=bool(on))
    return saved


CLAUDE_ALLOW_ALL = "bypassPermissions"


def permissions_screen(app, st, note=""):
    """Ask in Telegram before risky actions (default) or let the agent do everything."""
    ask = app.cfg.approvals
    text = ("🛡 Permissions\n\n"
            f"Now: {'ask me' if ask else 'allow everything'}.\n\n"
            "• 🛡 Ask me: when the agent wants to run a command or change something its "
            "rules do not allow, you get Allow / Deny buttons here and it waits for you.\n"
            "• ⚡ Allow everything: the agent does whatever it decides without asking, like "
            "Claude's --dangerously-skip-permissions, Cursor's --force or Codex's full "
            "access. Fast, but nothing stops a wrong command.")
    if note:
        text = f"{note}\n\n{text}"
    rows = [[_btn(("✅ " if ask else "") + "🛡 Ask me", "h:perm:ask")],
            [_btn(("" if ask else "✅ ") + "⚡ Allow everything", "h:perm:all")],
            back_row()]
    return text, {"inline_keyboard": rows}


def set_permissions(app, allow_all):
    """Switch between asking (Allow / Deny buttons) and allowing everything, now and in
    secrets.env. Allowing everything turns approvals off for all agents (Cursor --force,
    Codex full access) and runs Claude in bypassPermissions mode; asking restores Claude's
    mode only if it was that one, so a hand-set mode is kept."""
    mode = app.cfg.permission_mode
    values = {"TG_AGENT_APPROVALS": "0" if allow_all else None}
    if allow_all:
        mode = CLAUDE_ALLOW_ALL
        values["TG_AGENT_CLAUDE_PERMISSION_MODE"] = CLAUDE_ALLOW_ALL
    elif mode == CLAUDE_ALLOW_ALL:
        mode = "acceptEdits"
        values["TG_AGENT_CLAUDE_PERMISSION_MODE"] = None
        values["TGCLAUDE_PERMISSION_MODE"] = None
    saved = False
    path = app.cfg.secrets_path
    if path:
        try:
            envfile.set_vars(path, values)
            saved = True
        except OSError as e:
            logger.warning("permissions: cannot write %s: %s", path, e)
    app.cfg = dataclasses.replace(app.cfg, approvals=not allow_all, permission_mode=mode)
    if not allow_all and hasattr(app, "start_approvals"):
        app.start_approvals()            # started in "allow everything": no broker yet
    app.audit(event="permissions", allow_all=bool(allow_all))
    return saved


def help_screen(app, st):
    text = ("❓ How it works\n\n"
            "Pick a project and an agent here, then just type the task as a message. "
            "The agent runs on your computer in that project and reports back in this chat.\n\n"
            "• Every message continues the current session; 🆕 New session starts fresh.\n"
            "• Send files or photos: the agent gets them with your message.\n"
            "• 📂 Folders (Pro) browses any folder you allow; ⚙️ Settings → 🧭 opens all "
            "folders.\n"
            "• Shortcuts: /menu, /new, /cancel, /project, /cd, /diag, /help.")
    return text, {"inline_keyboard": [back_row()]}


def pro_screen(app, st):
    if app.hooks.edition == "pro":
        status = getattr(app, "pro_status", "") or "Pro is on."
        return f"🔑 {status}", {"inline_keyboard": [back_row()]}
    text = ("⭐ Pro adds: all agents with switching, session history (resume), model choice, "
            "background tasks, auto-continue after usage limits, login from the phone, "
            "unlimited projects and file browsing.\n\n"
            f"Get a key from @{wizard.STORE_BOT}, then send it here as /license <key>.")
    rows = list(wizard.pro_offer_markup()["inline_keyboard"]) + [back_row()]
    return text, {"inline_keyboard": rows}


SCREENS = {"home": home, "prj": projects, "agt": agents, "set": settings,
           "help": help_screen, "pro": pro_screen, "nav": navigation_screen,
           "perm": permissions_screen}


def render(app, st, screen, note=""):
    fn = SCREENS[screen]
    with_note = (home, projects, agents, navigation_screen, permissions_screen)
    return fn(app, st, note) if note and fn in with_note else fn(app, st)


def send(app, chat_id, st, screen="home", note=""):
    text, markup = render(app, st, screen, note)
    app.tg.send_markup(chat_id, text, markup)


def show(app, cbq, chat_id, st, screen="home", note=""):
    """Redraw the tapped message as `screen`; send a new one if it cannot be edited."""
    text, markup = render(app, st, screen, note)
    if not app._edit_callback_message(cbq, text, markup):
        app.tg.send_markup(chat_id, text, markup)


def project_from_callback(app, data):
    """`h:p:<index>:<fingerprint>` -> Project, or None if the list changed since."""
    try:
        _, _, idx, fp = data.split(":", 3)
        project = app.cfg.projects[int(idx)]
    except (ValueError, IndexError):
        return None
    if fingerprint(project.path) != fp or not os.path.isdir(project.path):
        return None
    return project


def on_callback(app, cbq, chat_id, st, data):
    """Handle an `h:` button. Always answers the callback query exactly once."""
    action = data[len(PREFIX):]
    toast = None
    try:
        toast = _handler(action)(app, cbq, chat_id, st, action, data)
    except Exception:
        toast = FAILED_TOAST                     # the tap is answered, then the error goes up
        raise
    finally:
        app.tg.answer_cbq(cbq.get("id"), toast)


# Every button handler: (app, cbq, chat_id, st, action, data) -> the toast text or None.

def _on_screen(app, cbq, chat_id, st, action, data):
    if action == "prj":
        st.ui_page = None                         # back to the current project's page
    show(app, cbq, chat_id, st, action)


def _on_page(app, cbq, chat_id, st, action, data):
    try:
        st.ui_page = int(action[3:])
    except ValueError:
        st.ui_page = None
    show(app, cbq, chat_id, st, "prj")


def _on_project(app, cbq, chat_id, st, action, data):
    project = project_from_callback(app, data)
    if project is None:
        show(app, cbq, chat_id, st, "prj")
        return "The project list changed"
    if os.path.realpath(st.cwd) != project.path:
        app._cancel_running(st)
        navigation.enter_dir(st, project.path)
        app.set_menu_for(chat_id, st)
        app.persist.save_chat(chat_id, st)
    app.run_pending_prompt(chat_id, st)
    show(app, cbq, chat_id, st, "home")
    return project.name


def _on_agent(app, cbq, chat_id, st, action, data):
    name = action[2:]
    if name not in AGENT_LABELS:
        return "Unknown agent"
    if not app._agent_allowed(chat_id, st, name, quiet=True):
        show(app, cbq, chat_id, st, "pro")
        return "Switching agents is Pro"
    if name != st.backend or not st.backend_chosen:
        app._cancel_running(st)
        st.backend, st.backend_chosen = name, True
        st.active, st.session = False, None
        st.gen += 1
        app.set_menu_for(chat_id, st)
        app.persist.save_chat(chat_id, st)
    app.run_pending_prompt(chat_id, st)
    show(app, cbq, chat_id, st, "home")
    return AGENT_LABELS[name]


def _on_new(app, cbq, chat_id, st, action, data):
    if not app._ensure_backend_choice(chat_id, st, "new"):
        return None
    app._cancel_running(st)
    st.active, st.session = True, None
    st.gen += 1
    app.set_menu_for(chat_id, st)
    app.persist.save_chat(chat_id, st)
    show(app, cbq, chat_id, st, "home", "🆕 New session: send the task.")
    return "New session"


def _on_resume(app, cbq, chat_id, st, action, data):
    app._start_resume_action(chat_id, st)
    return "Session history"


def _on_cancel(app, cbq, chat_id, st, action, data):
    running = st.running
    if running:
        app._cancel_running(st)
    show(app, cbq, chat_id, st, "home")
    return "Stopping the task" if running else "Nothing is running"


def _on_diag(app, cbq, chat_id, st, action, data):
    app._send_diag(chat_id)
    return "Collecting the report..."


def _on_setup(app, cbq, chat_id, st, action, data):
    if not app._start_setup(chat_id, st, projects_only=action == "setprj"):
        return "A task is running"
    return None


def _on_navigation(app, cbq, chat_id, st, action, data):
    on = action == "nav:on"
    if on and not app.hooks.allows("free_navigation", 1):
        show(app, cbq, chat_id, st, "pro")
        return "This is a Pro feature"
    saved = set_free_navigation(app, on)
    app.set_menu_for(chat_id, st)
    note = "" if saved else "⚠️ Not saved to secrets.env: lasts until a restart."
    show(app, cbq, chat_id, st, "nav", note)
    return "All folders are open" if on else "Projects only"


def _on_permissions(app, cbq, chat_id, st, action, data):
    allow_all = action == "perm:all"
    saved = set_permissions(app, allow_all)
    note = "" if saved else "⚠️ Not saved to secrets.env: lasts until a restart."
    show(app, cbq, chat_id, st, "perm", note)
    return "Allow everything" if allow_all else "Ask me"


def _on_pro_command(app, cbq, chat_id, st, action, data):
    cmd = app.hooks.commands.get("/" + action[4:])
    if cmd is None or action[4:] not in dict(PRO_SHORTCUTS):
        show(app, cbq, chat_id, st, "pro")
        return "This is a Pro feature"
    cmd(app, chat_id, st, "")
    return None


def _on_outdated(app, cbq, chat_id, st, action, data):
    """A button from a newer or older version."""
    show(app, cbq, chat_id, st, "home")
    return "This menu is outdated"


_ACTIONS = {"new": _on_new, "res": _on_resume, "cancel": _on_cancel, "diag": _on_diag,
            "setup": _on_setup, "setprj": _on_setup,
            "nav:on": _on_navigation, "nav:off": _on_navigation,
            "perm:ask": _on_permissions, "perm:all": _on_permissions}
_PREFIXED = (("pg:", _on_page), ("p:", _on_project), ("a:", _on_agent),
             ("cmd:", _on_pro_command))


def _handler(action):
    if action in SCREENS:
        return _on_screen
    if action in _ACTIONS:
        return _ACTIONS[action]
    for prefix, fn in _PREFIXED:
        if action.startswith(prefix):
            return fn
    return _on_outdated
