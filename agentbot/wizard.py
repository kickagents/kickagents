"""First-run setup in Telegram: pair the owner, pick the agent, pick project folders.

Flow (the installer writes a one-time `TG_AGENT_SETUP_CODE` and prints a link
`t.me/<bot>?start=<code>`):

1. Pairing. While the whitelist is empty, the first person who sends that code becomes
   the owner: their Telegram id is saved to `TG_ALLOWED_USER_IDS` and the code is
   deleted. Without the code nobody is paired; a wrong code is ignored and counted.
2. Agent. Buttons for the agent CLIs found on this machine; saved as the default agent.
3. Projects. Buttons for git repositories found under the home folder, or a typed path;
   saved as `TG_AGENT_PROJECTS`. The scan starts in the background when the wizard opens
   and gets `SCAN_SECONDS`; on macOS it skips the privacy-guarded folders (Desktop,
   Documents, Downloads...), whose first look waits for a dialog on the Mac's screen.
4. Permissions. Ask in Telegram before risky actions (Allow / Deny buttons, the default) or
   allow everything, like the agents' own "skip permissions" modes (`TG_AGENT_APPROVALS=0`).
5. Folders. Only the chosen projects (default) or every folder (`TG_AGENT_FREE_NAVIGATION`,
   Pro).

Settings are written to `secrets.env` and applied at once, no restart. Until projects are
chosen the bot runs no agent (setup mode). `/setup` runs steps 2-5 again, with the current
projects listed first and ticked; it does not start while a task runs in the chat.
"Add or remove projects" opens only step 3 once an agent is chosen: Save changes the
projects and keeps the agent, permissions and folders setting as they are.
"""

from __future__ import annotations

import dataclasses
import hmac
import logging
import os
import re
import shutil
import stat
import sys
import threading
import time

from . import envfile, hooks, keyboard, oscompat
from .config import Project

logger = logging.getLogger(__name__)

STORE_BOT = "kickagents_bot"     # official store bot: trials, purchases, your license key


def pro_offer_markup():
    """URL buttons to the store bot (Telegram opens it; nothing is sent from here)."""
    base = f"https://t.me/{STORE_BOT}"
    return {"inline_keyboard": [
        [{"text": "🎁 Free 7-day Pro trial", "url": f"{base}?start=trial"}],
        [{"text": "⭐ Buy Pro", "url": base}],
    ]}


def send_pro_offer(app, chat_id, lead):
    app.tg.send_markup(
        chat_id,
        lead + f"\nGet a key from @{STORE_BOT}, then send it here as /license <key>. "
        "The key works only for your Telegram account.",
        pro_offer_markup())

AGENTS = (("claude", "Claude Code", "claude_bin"),
          ("cursor", "Cursor", "cursor_bin"),
          ("codex", "Codex", "codex_bin"))

MAX_PAIR_ATTEMPTS = 5
MAX_PAIR_FAILURES_TOTAL = 200          # all accounts together: bounds memory and guessing until restart
MAX_CANDIDATES = 8
SKIP_DIRS = {"Library", "Applications", "Pictures", "Movies", "Music", "Public",
             "node_modules", "venv", "target", "build", "dist", "vendor"}
# macOS guards Desktop, Documents, Downloads... (oscompat.MACOS_PRIVACY_DIRS): a bot
# started by launchd would wait for a dialog on the Mac's screen while the owner looks at
# the phone. They are not scanned on macOS; a project there is added by sending its path.
# The scan and a typed-path check run in their own threads, but the polling thread still
# waits for them, bounded by these limits (other updates wait that long during setup).
SCAN_SECONDS = 3.0                     # the folder scan never holds the wizard longer
PATH_CHECK_SECONDS = 5.0               # a typed path: how long to wait for a slow disk
PATH_REUSE_SECONDS = 120.0             # a timed-out check's late answer stays valid this long
FOLDER_OK, FOLDER_MISSING, FOLDER_DENIED, FOLDER_SLOW = "ok", "missing", "denied", "slow"
_path_checks = {}                      # typed path -> its check still running (one per path)
_path_checks_lock = threading.Lock()


def example_path():
    """A project path that looks right on this system, for the folders step."""
    if oscompat.IS_WINDOWS:
        return r"C:\Users\me\work\api"
    return "/Users/me/work/api" if sys.platform == "darwin" else "/home/me/work/api"


def find_agents(cfg):
    """[(name, label, path)] for agent CLIs present on this machine."""
    found = []
    for name, label, attr in AGENTS:
        binary = os.path.expanduser(getattr(cfg, attr, "") or name)
        path = shutil.which(binary)
        if not path and oscompat.IS_WINDOWS and os.path.isfile(binary):
            path = binary              # a full path to a .py or .exe without PATHEXT match
        if path:
            found.append((name, label, path))
    return found


def privacy_dirs():
    """Home folder names never scanned on this system (macOS only)."""
    return oscompat.privacy_guarded_home_dirs()


def _scan(root, max_depth, budget, found):
    """Walk `root`, appending (repo, last activity) to `found` as repositories turn up,
    so a walk stopped by the time limit still returns what it saw."""
    guarded = privacy_dirs()
    visited = 0
    stack = [(os.path.realpath(root), 0)]
    while stack and visited < budget:
        path, depth = stack.pop()
        visited += 1
        if os.path.isdir(os.path.join(path, ".git")):
            found.append((path, last_activity(path)))
            continue
        if depth >= max_depth:
            continue
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(".") or e.name in SKIP_DIRS or \
                    (depth == 0 and e.name in guarded):
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append((e.path, depth + 1))
            except OSError:
                continue


def find_repos(root, max_depth=3, limit=MAX_CANDIDATES, budget=4000, timeout=None):
    """Git repositories under `root` (not descending into them), newest first.

    The walk runs in its own thread and gets `timeout` seconds: a folder that blocks (a
    macOS privacy dialog nobody answers, a dead network mount) cannot hold the setup
    wizard. What was found by then is returned; the blocked thread is a daemon and ends
    with the bot. `timeout` defaults to SCAN_SECONDS."""
    timeout = SCAN_SECONDS if timeout is None else timeout
    found = []

    def work():
        try:
            _scan(root, max_depth, budget, found)
        except Exception as e:  # noqa: BLE001 - the wizard goes on with what it has
            logger.warning("setup: folder scan failed: %s", e)
    t = threading.Thread(target=work, daemon=True, name="repo-scan")
    try:
        t.start()
    except RuntimeError as e:          # cannot start a thread: no suggestions, typed paths work
        logger.warning("setup: cannot scan for projects: %s", e)
        return []
    t.join(timeout)
    if t.is_alive():
        logger.warning("setup: the folder scan of %s took over %.0f s; showing what it found",
                       root, timeout)
    repos = list(found)
    return [p for p, _ in sorted(repos, key=lambda r: r[1], reverse=True)[:limit]]


class RepoScan:
    """find_repos started in the background when the wizard opens, so the projects step
    usually has its list ready by the time the agent is picked."""

    def __init__(self, root):
        self.repos = []
        self._thread = threading.Thread(target=self._run, args=(root,), daemon=True,
                                        name="repo-prefetch")
        try:
            self._thread.start()
        except RuntimeError as e:
            logger.warning("setup: cannot scan for projects: %s", e)

    def _run(self, root):
        try:
            self.repos = find_repos(root)
        except Exception as e:  # noqa: BLE001
            logger.warning("setup: folder scan failed: %s", e)

    def result(self):
        if self._thread.ident is not None:
            self._thread.join(SCAN_SECONDS + 1)
        return list(self.repos)


def _check_folder_now(text):
    """(real path or "", FOLDER_*), on the calling thread."""
    try:
        real = os.path.realpath(os.path.expanduser(text))
        st = os.stat(real)
    except PermissionError:            # macOS: the privacy dialog was denied
        return "", FOLDER_DENIED
    except (OSError, ValueError):      # missing; Windows: an unreachable network share
        return "", FOLDER_MISSING
    return (real, FOLDER_OK) if stat.S_ISDIR(st.st_mode) else ("", FOLDER_MISSING)


def check_folder(text, timeout=None):
    """A typed path -> (real path or "", FOLDER_*). In its own thread, waited for up to
    `timeout` (PATH_CHECK_SECONDS): on macOS the first look into Desktop, Documents or
    Downloads waits for the privacy dialog, and a sleeping network drive can take long to
    spin up. A check that timed out is reused when the same path is sent again (its answer
    too, if it came within PATH_REUSE_SECONDS), so resends do not pile up threads."""
    timeout = PATH_CHECK_SECONDS if timeout is None else timeout
    with _path_checks_lock:
        running = _path_checks.get(text)
        if running is not None and not running[0].is_alive() and \
                time.monotonic() - running[1].get("done", 0) > PATH_REUSE_SECONDS:
            running = None                     # an old answer: look again
        if running is None:
            box = {}

            def work():
                box["result"] = _check_folder_now(text)
                box["done"] = time.monotonic()
            running = (threading.Thread(target=work, daemon=True, name="path-check"), box)
            try:
                running[0].start()
            except RuntimeError:       # cannot start a thread: check here
                return _check_folder_now(text)
            _path_checks[text] = running
    thread, box = running
    thread.join(timeout)
    if thread.is_alive():
        return "", FOLDER_SLOW
    with _path_checks_lock:
        if _path_checks.get(text) is running:
            del _path_checks[text]             # answered: the next send looks again
    return box.get("result", ("", FOLDER_MISSING))


def last_activity(repo):
    """When the repository was last worked in: a commit, checkout, fetch or `git add`
    touches one of these files. The `.git` folder's own time barely moves, so sorting by
    it put old repositories on top."""
    newest = 0.0
    for name in ("index", "HEAD", "FETCH_HEAD", "ORIG_HEAD", os.path.join("logs", "HEAD")):
        try:
            newest = max(newest, os.stat(os.path.join(repo, ".git", name)).st_mtime)
        except OSError:
            continue
    return newest


def projects_value(paths):
    """'name=/path;name2=/path2' with unique names."""
    used, parts = set(), []
    for path in paths:
        base = os.path.basename(path.rstrip("/")) or "project"
        name, n = base, 2
        while name.lower() in used:
            name, n = f"{base}-{n}", n + 1
        used.add(name.lower())
        parts.append((name, path))
    return parts


class Wizard:
    def __init__(self, app):
        self.app = app
        self.chats = {}                 # chat_id -> {"step", "agent", "cands", "sel"}
        self.failed = {}                # user_id -> wrong pairing attempts

    # -- state --
    @property
    def cfg(self):
        return self.app.cfg

    def setup_pending(self):
        """True until projects are chosen (and free navigation is not on)."""
        return not self.cfg.projects and self.cfg.restrict_to_project

    def active(self, chat_id):
        return chat_id in self.chats

    def _save(self, values):
        path = self.cfg.secrets_path
        if not path:
            return False
        try:
            envfile.set_vars(path, values)
            return True
        except OSError as e:
            logger.warning("setup: cannot write %s: %s", path, e)
            return False

    # -- 1. pairing --
    def on_unpaired(self, chat_id, user_id, text):
        """A message while the whitelist is empty."""
        tg, code = self.app.tg, self.cfg.setup_code
        if not code:
            tg.send(chat_id, f"⚠️ This bot has no owner yet. Your user id: {user_id}\n"
                             "Run the installer again to get a pairing link, or put this id "
                             "in TG_ALLOWED_USER_IDS and restart.")
            return
        if self.failed.get(user_id, 0) >= MAX_PAIR_ATTEMPTS or \
                sum(self.failed.values()) >= MAX_PAIR_FAILURES_TOTAL:
            return
        sent = text.strip()
        if sent.lower().startswith("/start"):
            sent = sent[6:].strip()
        if not sent:                                 # plain /start: explain, no penalty
            tg.send(chat_id, "👋 Open the pairing link the installer printed, or send "
                             "the pairing code from the terminal.")
            return
        if not hmac.compare_digest(sent.encode(), code.encode()):
            self.failed[user_id] = self.failed.get(user_id, 0) + 1
            self.app.audit(event="pair_denied", user_id=user_id)
            tg.send(chat_id, "❌ Wrong pairing code.")
            return
        self._save({"TG_ALLOWED_USER_IDS": str(user_id), "TG_AGENT_SETUP_CODE": None})
        self.app.cfg = dataclasses.replace(self.cfg, allowed_ids={user_id}, setup_code="")
        self.app.audit(event="paired", user_id=user_id)
        tg.send(chat_id, "✅ Paired. This bot now answers only you.")
        self.start(chat_id)

    # -- 2. agent --
    def start(self, chat_id, projects_only=False):
        """Open the wizard. `projects_only` jumps straight to the project picker and
        Save applies only the projects (the caller checks an agent is configured)."""
        # the current projects come first and ticked: running setup again to add one must
        # not drop the others (Done saves exactly the ticked list)
        cands = []
        for project in self.cfg.projects:
            try:
                path = os.path.realpath(project.path)
            except OSError:            # Windows: an unreachable network share
                path = project.path
            if path not in cands:
                cands.append(path)
        self.chats[chat_id] = {"step": "agent", "agent": "", "cands": cands,
                               "sel": set(range(len(cands))), "scanned": False}
        if projects_only:
            self.chats[chat_id].update(step="projects", projects_only=True)
            self._ask_projects(chat_id)
            return
        # the scan runs while the owner picks the agent
        self.chats[chat_id]["scan"] = RepoScan(self._home())
        self._ask_agent(chat_id)

    def _home(self):
        return self.cfg.home_dir or os.path.expanduser("~")

    def _ask_agent(self, chat_id):
        found = find_agents(self.cfg)
        if not found:
            self.app.tg.send_markup(
                chat_id,
                "No agent CLI found on this computer. Install and log in to at least one:\n"
                "• Claude Code: claude\n• Cursor: cursor-agent login\n• Codex: codex login",
                {"inline_keyboard": [[{"text": "🔄 Check again", "callback_data": "wz:recheck"}]]})
            return
        rows = [[{"text": label, "callback_data": f"wz:agent:{name}"}]
                for name, label, _ in found]
        note = "" if self.app.hooks.allows("agents", 2) else \
            "\nThe free edition uses one agent; Pro switches between all of them."
        self.app.tg.send_markup(chat_id, "1/4 · Which agent should the bot run?" + note,
                                {"inline_keyboard": rows})

    # -- 3. projects --
    def _ask_projects(self, chat_id, edit_cbq=None):
        w = self.chats[chat_id]
        if not w.get("scanned"):
            w["scanned"] = True
            scan = w.pop("scan", None)
            found = scan.result() if scan is not None else find_repos(self._home())
            w["cands"] += [p for p in found if p not in w["cands"]]
        rows = [[{"text": ("☑️ " if i in w["sel"] else "⬜ ") + self._label(p),
                  "callback_data": f"wz:prj:{i}"}] for i, p in enumerate(w["cands"])]
        only = w.get("projects_only")
        rows.append([{"text": "✅ Save" if only else "✅ Done", "callback_data": "wz:done"}])
        cap = hooks.FREE_LIMITS["projects"]
        note = "" if self.app.hooks.allows("projects", cap + 1) else \
            f" The free edition uses up to {cap}."
        found = ("Your current projects are ticked; untick one to remove it. "
                 if self.cfg.projects and w["cands"] else
                 "Your git projects, most recently worked on first. " if w["cands"] else
                 "No git projects found in your home folder. ")
        text = ("📁 " if only else "2/4 · ") + (f"Which folders may the agent work in? {found}"
                "The bot starts agents only there. "
                "This is not a sandbox: an agent's own commands can still reach other files. "
                "For an OS sandbox (Cursor/Codex) set TG_AGENT_SANDBOX=1."
                f"{note}\nTap to select, or send a full path like {example_path()}."
                + ("\nDesktop, Documents and Downloads are not searched, as macOS would ask "
                   "on the Mac's screen first; send a path there to add one."
                   if privacy_dirs() else "")
                + ("\nThen tap Save; the agent and other settings stay as they are."
                   if only else ""))
        markup = {"inline_keyboard": rows}
        if edit_cbq is not None and self.app._edit_callback_message(edit_cbq, text, markup):
            return
        # a typed path updates the list already in the chat instead of sending it again
        tg = self.app.tg
        if w.get("list_mid") and tg.edit_message(chat_id, w["list_mid"], text, markup):
            return
        w["list_mid"] = tg.send_card(chat_id, text, markup, silent=False)

    # -- 4. permissions --
    def _ask_permissions(self, chat_id, cbq=None):
        w = self.chats[chat_id]
        names = ", ".join(n for n, _ in projects_value(
            [w["cands"][i] for i in sorted(w["sel"])]))
        text = (f"Projects: {names}\n\n"
                "3/4 · Should the agent ask you before risky actions?\n\n"
                "• 🛡 Ask me: when the agent wants to run a command or change something its "
                "rules do not allow, you get Allow / Deny buttons here and it waits for you.\n"
                "• ⚡ Allow everything: the agent does whatever it decides without asking, "
                "like Claude's --dangerously-skip-permissions, Cursor's --force or Codex's "
                "full access. Fast, but nothing stops a wrong command.\n\n"
                "You can change this later in ⚙️ Settings.")
        rows = [[{"text": "🛡 Ask me (recommended)", "callback_data": "wz:perm:ask"}],
                [{"text": "⚡ Allow everything", "callback_data": "wz:perm:all"}]]
        self._show(chat_id, cbq, text, rows)

    # -- 5. folders --
    def _ask_folders(self, chat_id, cbq=None):
        w = self.chats[chat_id]
        pro = self.app.hooks.allows("free_navigation", 1)
        text = ("Permissions: " + ("⚡ allow everything" if w.get("allow_all") else "🛡 ask me")
                + "\n\n4/4 · Where may you go with 📂 Folders and /cd?\n\n"
                "• 📁 Only my projects: the agent starts only in the folders you picked.\n"
                "• 🧭 Any folder: browse the whole computer (/cd .. goes up) and start the "
                "agent anywhere your user can.\n\n"
                "You can change this later in ⚙️ Settings.")
        rows = [[{"text": "📁 Only my projects (recommended)", "callback_data": "wz:nav:off"}],
                [{"text": "🧭 Any folder" + ("" if pro else " 🔒 Pro"),
                  "callback_data": "wz:nav:on"}]]
        self._show(chat_id, cbq, text, rows)

    def _show(self, chat_id, cbq, text, rows):
        markup = {"inline_keyboard": rows}
        if cbq is not None and self.app._edit_callback_message(cbq, text, markup):
            return
        self.app.tg.send_markup(chat_id, text, markup)

    def _label(self, path):
        """'api · ~/work' : the project's name first, then where it lives."""
        parent = self._short(os.path.dirname(path)) or "/"
        if parent == (self.cfg.home_dir or os.path.expanduser("~")):
            parent = "~"
        return f"{os.path.basename(path) or path} · {parent}"

    def _short(self, path):
        home = self.cfg.home_dir or os.path.expanduser("~")
        return "~" + path[len(home):] if path.startswith(home + os.sep) else path

    def on_text(self, chat_id, text):
        """A typed folder path during the projects step. True if consumed."""
        w = self.chats.get(chat_id)
        t = text.strip()
        # "/Users/me/api" is a path, "/diag" is a command; on Windows also C:\work, \\srv\x
        is_path = t.startswith("~") or (t.startswith("/") and "/" in t[1:]) or \
            (oscompat.IS_WINDOWS and re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", t) is not None)
        if not w or w["step"] != "projects" or not is_path:
            return False
        real, state = check_folder(t)
        mac = oscompat.is_macos()
        if state == FOLDER_SLOW:
            self.app.tg.send(chat_id, f"⏳ {t} did not answer in time. " + (
                "If the Mac shows a dialog asking to allow access to a folder, allow it (or "
                "in System Settings, Privacy & Security, Files and Folders), then send the "
                "path again. " if mac else "")
                + "A slow or sleeping network drive can take a while to wake up: send the "
                "path again in a moment.")
            return True
        if state == FOLDER_DENIED:
            self.app.tg.send(chat_id, (
                f"🔒 macOS denied access to {t}. Allow it in System Settings, Privacy & "
                "Security, Files and Folders (or Full Disk Access), then send the path again."
                if mac else f"🔒 No permission to open {t}. Give the bot's user access to "
                "it, then send the path again."))
            return True
        if not real:
            self.app.tg.send(chat_id, f"Not a folder: {t}")
            return True
        if real not in w["cands"]:
            w["cands"].append(real)
        w["sel"].add(w["cands"].index(real))
        self._ask_projects(chat_id)
        return True

    # -- buttons --
    def on_callback(self, cbq, chat_id, data):
        tg, cbq_id = self.app.tg, cbq.get("id")
        w = self.chats.get(chat_id)
        if w is None:
            tg.answer_cbq(cbq_id, "Setup is closed. Send /setup to start again.")
            return
        if data == "wz:recheck":
            tg.answer_cbq(cbq_id)
            self._ask_agent(chat_id)
        elif data.startswith("wz:agent:"):
            name = data[len("wz:agent:"):]
            if name not in {n for n, _, _ in find_agents(self.cfg)}:
                tg.answer_cbq(cbq_id, "Agent not found")
                return
            w["agent"], w["step"] = name, "projects"
            tg.answer_cbq(cbq_id, name.capitalize())
            self.app._edit_callback_message(cbq, f"Agent: {name.capitalize()}")
            self._ask_projects(chat_id)
        elif data.startswith("wz:prj:"):
            try:
                i = int(data[len("wz:prj:"):])
            except ValueError:
                return tg.answer_cbq(cbq_id)
            if 0 <= i < len(w["cands"]):
                w["sel"] ^= {i}
            tg.answer_cbq(cbq_id)
            self._ask_projects(chat_id, edit_cbq=cbq)
        elif data == "wz:done":
            if not w["sel"]:
                tg.answer_cbq(cbq_id, "Pick at least one folder")
                return
            tg.answer_cbq(cbq_id)
            if w.get("projects_only"):
                self._finish(chat_id, cbq)
                return
            w["step"] = "permissions"
            self._ask_permissions(chat_id, cbq)
        elif data in ("wz:perm:ask", "wz:perm:all") and w["step"] == "permissions":
            w["allow_all"] = data == "wz:perm:all"
            w["step"] = "folders"
            tg.answer_cbq(cbq_id, "Allow everything" if w["allow_all"] else "Ask me")
            self._ask_folders(chat_id, cbq)
        elif data in ("wz:nav:off", "wz:nav:on") and w["step"] == "folders":
            if data == "wz:nav:on" and not self.app.hooks.allows("free_navigation", 1):
                tg.answer_cbq(cbq_id, "Every folder is a Pro feature")
                return
            w["free_nav"] = data == "wz:nav:on"
            tg.answer_cbq(cbq_id)
            self._finish(chat_id, cbq)
        else:
            tg.answer_cbq(cbq_id)

    def _finish(self, chat_id, cbq=None):
        w = self.chats.pop(chat_id)
        paths = [w["cands"][i] for i in sorted(w["sel"]) if os.path.isdir(w["cands"][i])]
        named = projects_value(paths)
        value = ";".join(f"{n}={p}" for n, p in named)
        values = {"TG_AGENT_PROJECTS": value}
        if not w.get("projects_only"):         # the projects shortcut keeps the agent
            values["TG_AGENT_DEFAULT_AGENT"] = w["agent"] or None
        saved = self._save(values)
        app = self.app
        from . import ui  # ui imports this module
        if "allow_all" in w:
            saved = ui.set_permissions(app, w["allow_all"]) and saved
        projects = tuple(Project(name=n, path=p) for n, p in named)
        # the projects are the shortcuts and the start folder; step 5 (free navigation)
        # is applied after them, so closing it moves chats into the new projects
        app.cfg = dataclasses.replace(app.cfg, projects=projects,
                                      start_dir=projects[0].path,
                                      default_backend=w["agent"] or app.cfg.default_backend)
        app._limit_projects()
        app.store._start_dir = app.cfg.start_dir
        app.store._default_backend = app.cfg.default_backend
        if "free_nav" in w and w["free_nav"] != (not app.cfg.restrict_to_project):
            saved = ui.set_free_navigation(app, w["free_nav"]) and saved
        st = app.store.get(chat_id)
        st.cwd, st.active, st.session = app.cfg.start_dir, False, None
        if w["agent"]:
            # a fresh setup has nothing to resume: the owner's next message is the first task
            st.backend, st.backend_chosen, st.active = w["agent"], True, True
            st.gen += 1
        elif w.get("projects_only"):
            # the chat keeps its agent and starts fresh in the first project
            st.active = True
            st.gen += 1
        app.persist.save_chat(chat_id, st)
        app.audit(event="setup_done", projects=[p for _, p in named], agent=w["agent"],
                  projects_only=bool(w.get("projects_only")))
        agent = w["agent"] or (st.backend if st.backend_chosen else app.cfg.default_backend)
        lines = ["✅ Projects saved." if w.get("projects_only") else "🎉 Setup done.",
                 f"Agent: {agent.capitalize()}",
                 "Projects: " + ", ".join(n for n, _ in named),
                 "Permissions: " + ("⚡ allow everything" if not app.cfg.approvals
                                    else "🛡 ask me"),
                 "Folders: " + ("🧭 any folder" if not app.cfg.restrict_to_project
                                else "📁 only my projects")]
        if getattr(app, "_project_notice", ""):
            lines.append(app._project_notice)
        if not saved:
            lines.append("⚠️ Could not save to secrets.env: settings last until restart.")
        if st.active:
            lines += ["", f"📁 {st.cwd}",
                      'Send your first task now, for example: "what does this project do?"']
        if cbq is not None:
            app._edit_callback_message(cbq, "\n".join(lines))
        else:
            app.tg.send(chat_id, "\n".join(lines))
        app.set_menu_for(chat_id, st)
        keyboard.ensure(app, chat_id, st)
        if not st.active:
            app._send_project_actions(chat_id, st)
        if app.hooks.edition == "free":
            send_pro_offer(app, chat_id, "⭐ Optional: Pro adds all agents with switching, "
                           "background tasks, auto-continue after usage limits, login from "
                           "the phone, unlimited projects and file browsing.")

    def remind(self, chat_id):
        """Any other message while setup is pending."""
        if not self.active(chat_id):
            self.start(chat_id)
            return
        w = self.chats[chat_id]
        self.app.tg.send(chat_id, "Finish the setup first: "
                         + {"agent": "pick an agent above.",
                            "projects": "pick folders above and tap Done.",
                            "permissions": "choose how the agent asks for permission above.",
                            "folders": "choose where you may go above."}.get(
                                w["step"], "finish the step above."))

