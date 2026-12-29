"""Application: wiring, shared chat state helpers, startup notices and the poll loop.
Commands live in commands.py, message intake in intake.py, menus in menus.py."""

import dataclasses
import json
import logging
import os
import random
import sys
import threading
import time
from datetime import datetime, timezone

from . import agent, approvals, backends, hooks, logs, navigation, oscompat, redact, wizard
from .commands import CommandsMixin
from .config import EXIT_CONFIG, FREE_NAVIGATION_WARNING, Config, ConfigError, scrub_secret_env

# kept importable from agentbot.app for older callers
from .intake import ALBUM_WINDOW_SEC, SPLIT_MIN_LEN, SPLIT_WINDOW_SEC, IntakeMixin, _attachment_meta  # noqa: F401
from .menus import HELP, _command_menu, _fmt_eta  # noqa: F401  (HELP: kept importable here)
from .persist import Persist, replayed
from .state import Store
from .telegram import Telegram

logger = logging.getLogger(__name__)

SETUP_REPROMPT_SEC = 12 * 3600       # a restart re-sends the setup wizard at most this often


class App(CommandsMixin, IntakeMixin):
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
        return self._wizard

    def apply_edition(self):
        """Re-apply edition-dependent state after Pro turned on or off at runtime."""
        self.tg.text_transforms = self.hooks.text_transforms
        full = getattr(self, "_full_projects", None)
        if full and len(full) > len(self.cfg.projects):
            self.cfg = dataclasses.replace(self.cfg, projects=full)
        self._project_notice = ""
        self._limit_projects()
        self._refresh_model_choice()             # a /model choice works at once, no restart
        for cid in self.cfg.allowed_ids:
            self.set_menu_for(cid, self.store.get(cid))

    # -- audit --
    def audit(self, **kw):
        """Append one JSON line to the audit log (0600). Text values are masked like an
        outgoing message (redact.py): a prompt or an error can carry a pasted token."""
        kw = {k: redact.redact(v) if isinstance(v, str) else v for k, v in kw.items()}
        kw["ts"] = datetime.now(timezone.utc).isoformat()
        line = json.dumps(kw, ensure_ascii=False)
        try:
            fd = os.open(self.cfg.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:                     # the bot goes on without its audit trail
            logs.warn_now_and_then(logger, "audit:" + self.cfg.log_path,
                                   "cannot write the audit log %s: %s", self.cfg.log_path, e)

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
                agent.kill_tree(p.pid)           # the agent and its background commands

    def _refresh_model_choice(self):
        """Model choice is Pro: without it the saved choice is kept but not used. New chats
        take the store's flag, existing ones are updated here (at startup and whenever Pro
        turns on or off)."""
        self.store.model_choice = "/model" in self.hooks.commands
        # a list: /license turns Pro on from its download thread while chats may be added
        for _, st in list(self.store.items()):
            st.model_choice = self.store.model_choice

    def _normalize_restored_state(self):
        self._refresh_model_choice()
        for chat_id, st in self.store.items():
            self._apply_default_backend(st)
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

    def _limit_notice(self, chat_id, st):
        """Free edition: say when to come back. Auto-continue at reset is Pro."""
        reset = st.limit_reset_epoch or 0.0
        when = f" It resets {_fmt_eta(reset)}." if reset and reset > time.time() else ""
        self.tg.send(chat_id, f"🛑 Usage limit reached.{when} Resend your request then.")

    def _login_notice(self, chat_id, st):
        """Free edition: log in on the computer. Logging in from the phone is Pro."""
        argv = backends.get(st.backend).login_argv(self.cfg)
        how = f": run `{' '.join(argv)}`" if argv else ""
        self.tg.send(chat_id, f"🔑 {st.backend.capitalize()} is not logged in. Log in on the "
                              f"computer{how}, then resend.")

    def _startup_notices(self):
        for cid in self.cfg.allowed_ids:
            if not self.cfg.restrict_to_project:             # explicit opt-in: say so
                self.tg.send(cid, f"⚠️ {FREE_NAVIGATION_WARNING}")
            if getattr(self, "_project_notice", ""):
                self.tg.send(cid, self._project_notice)

    def _restart_notices(self):
        """Runs that were going when the bot stopped (crash, restart, Pro update). Their
        agents were left running on purpose and may still finish, but nothing reads their
        answer or approval prompts any more: tell the owner, and take the dead Stop button
        off the old card. Nothing is killed. Never stops the startup."""
        try:
            pending = self.persist.pop_pending()
        except Exception as e:  # never stop the startup over the journal
            logger.warning("restart journal: %s", e, exc_info=True)
            return
        allowed = self.cfg.allowed_ids
        for item in pending:
            try:
                if isinstance(item, tuple):                  # older shape: (chat_id, prompt)
                    item = {"chat_id": item[0], "prompt": item[1]}
                chat_id = item["chat_id"]
                if allowed and chat_id not in allowed:
                    continue
                if item.get("card"):
                    self.tg.call("editMessageReplyMarkup", {
                        "chat_id": chat_id, "message_id": item["card"],
                        "reply_markup": json.dumps({"inline_keyboard": []})}, timeout=15)
            except Exception as e:  # noqa: BLE001 - an old card may be gone: still notify
                logger.warning("restart notice card: %s", e)
            try:
                self.tg.send(item["chat_id"], self._restart_notice_text(item))
            except Exception as e:  # noqa: BLE001
                logger.warning("restart notice: %s", e)

    def _restart_notice_text(self, item):
        name = item.get("backend") or ""
        backend = backends.REGISTRY.get(name)
        label = (getattr(backend, "label", "") or name.capitalize()) if backend else ""
        cwd = item.get("cwd") or ""
        folder = os.path.basename(os.path.normpath(cwd)) if cwd else ""
        prompt = " ".join(str(item.get("prompt") or "").split())
        task = f" (“{prompt[:60]}{'…' if len(prompt) > 60 else ''}”)" if prompt else ""
        if label and folder:
            head = f"⚠️ The bot restarted while {label} was working in `{folder}`{task}."
        elif label:
            head = f"⚠️ The bot restarted while {label} was working{task}."
        else:
            head = f"⚠️ The bot restarted while your request was running{task}."
        if oscompat.pid_alive(item.get("pid")) is False:
            state = "The agent has stopped too, so the task may be unfinished."
        else:
            state = "The agent may still finish, but its answer will not come here."
        again = "Send the task again or /resume to continue." \
            if "/resume" in self.hooks.commands else "Send the task again to continue."
        return f"{head} {state} {again}"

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
                st = self.store.get(cid)
                if time.time() - (st.setup_prompted or 0) < SETUP_REPROMPT_SEC:
                    continue                  # already asked: the earlier message still works
                st.setup_prompted = time.time()
                self.persist.save_chat(cid, st)
                self.wiz().start(cid)

    # -- edition limits (soft: answered by Pro via hooks.allows) --
    def _limit_free_navigation(self):
        """Free navigation over the whole disk is Pro. Free edition: fall back to the
        project allowlist, or refuse to start when there is none."""
        if self.cfg.restrict_to_project or self.hooks.allows("free_navigation", 1):
            return
        if not self.cfg.projects:
            raise ConfigError("[fatal] Free navigation is a Pro feature. Set TG_AGENT_PROJECTS to "
                     "the folders the bot may use.")
        self.cfg = dataclasses.replace(self.cfg, restrict_to_project=True)
        logger.info("Free navigation is a Pro feature; using TG_AGENT_PROJECTS.")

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
        logger.info("%s", self._project_notice)

    # -- polling problems --
    def _poll_error(self, err):
        """Explain a getUpdates failure once and return how long to wait.

        409 means Telegram will not hand us updates: either a webhook is set on this bot
        (getUpdates and webhooks exclude each other: remove it) or another copy of the bot
        is polling the same token (say so to the owner, once an hour)."""
        code = getattr(err, "code", None)
        if code == 401:
            # the token was revoked or mistyped: every retry gets the same answer. One getMe
            # first, so a 401 from a proxy or a captive portal does not stop a working bot
            try:
                self.tg.call("getMe", {}, timeout=15)
            except Exception as e:  # noqa: BLE001
                if getattr(e, "code", None) == 401:
                    logger.error("Telegram rejected the bot token (401 Unauthorized).")
                    raise SystemExit(EXIT_TOKEN) from None
            logger.warning("getUpdates: 401, but getMe works or did not answer; trying again")
            return 3
        if code != 409:
            self._conflict_since = None
            logger.warning("getUpdates: %s", err)
            return 3
        desc = _error_description(err).lower()
        if "webhook" in desc:
            try:
                self.tg.call("deleteWebhook", {}, timeout=15)
                logger.info("This bot had a webhook set; removed it so polling works.")
            except Exception as e:  # noqa: BLE001
                logger.warning("deleteWebhook: %s", e)
            return 1
        now = time.time()
        since = getattr(self, "_conflict_since", None) or now
        self._conflict_since = since
        if now - since >= CONFLICT_GIVE_UP_SEC:
            # no update for minutes: the other copy keeps them all. Stop instead of
            # fighting it forever (crashguard tells the owner and keeps this one stopped)
            logger.error("Another copy of this bot kept Telegram's updates for %d minutes.",
                         CONFLICT_GIVE_UP_SEC // 60)
            raise SystemExit(EXIT_CONFLICT)
        if now - getattr(self, "_conflict_noticed", 0.0) >= CONFLICT_NOTICE_SEC:
            self._conflict_noticed = now
            msg = ("⚠️ Another copy of this bot is running with the same token, so Telegram "
                   "gives the messages to only one of them. Stop the other copy "
                   "(another computer, an old install, a terminal window).")
            logger.error("%s", msg)
            for cid in self.cfg.allowed_ids:
                try:
                    self.tg.send(cid, msg)
                except Exception:  # noqa: BLE001
                    pass
        return random.uniform(10, 30)            # two copies must not poll in lockstep

    def start_approvals(self):
        """Start the Allow / Deny broker when approvals are on and it is not running yet:
        at startup, and when Settings switches from "allow everything" back to "ask me"
        (a bot started in "allow everything" has no broker)."""
        if getattr(self.cfg, "approvals", False) and approvals.BROKER is None:
            try:
                approvals.BROKER = approvals.ApprovalBroker(
                    self.tg, self.cfg.approval_timeout_sec).start()
            except OSError as e:                             # no Unix sockets: old behaviour
                logger.warning("approvals off: %s", e)

    # -- main loop --
    def run(self):
        for cid in self.cfg.allowed_ids:
            st = self.store.get(cid)
            self._ensure_allowed_state(cid, st)
            self.set_menu_for(cid, st)
        self.start_approvals()
        self.hooks.emit("startup", self)                     # Pro: re-arm auto-continue
        self._restart_notices()                              # restarted mid-request
        self._startup_notices()
        self._startup_setup()
        self.audit(event="startup", allowed_ids=sorted(self.cfg.allowed_ids))
        print(f"[ok] bot started ({self.hooks.edition} edition). "
              f"whitelist={sorted(self.cfg.allowed_ids) or 'EMPTY'}", flush=True)
        offset = None
        # an update handled just before a crash comes back once more (its offset was never
        # confirmed): skip it instead of running the same prompt twice (CORE-E2E-21)
        bot_id = str(self.cfg.bot_token or "").split(":", 1)[0]     # public part only
        try:
            handled = self.persist.handled_upto(bot_id)
        except Exception:  # noqa: BLE001 - never stop the startup over the state file
            handled = None
        while True:
            try:
                resp = self.tg.get_updates(offset)
            except Exception as e:  # noqa: BLE001
                time.sleep(self._poll_error(e))
                continue
            if not resp.get("ok"):
                time.sleep(3)
                continue
            self._conflict_since = None                    # updates come to this copy
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                if replayed(upd["update_id"], handled):
                    logger.info("update %s was handled before the restart; skipped",
                                upd["update_id"])
                    continue
                try:
                    self.persist.mark_update(upd["update_id"], bot_id)
                except Exception as e:  # noqa: BLE001 - a full disk must not stop the bot
                    logger.warning("cannot save the update id: %s", e)
                try:
                    if upd.get("callback_query"):
                        self.handle_callback(upd["callback_query"])
                    elif upd.get("message"):
                        self.handle_message(upd["message"])
                except Exception:                # one bad update must not stop the bot
                    logger.exception("update %s failed", upd.get("update_id"))


CONFLICT_NOTICE_SEC = 3600
CONFLICT_GIVE_UP_SEC = 180       # 409 with no update in between this long: stop (exit 76)
EXIT_CONFLICT = 76               # the codes crashguard and the service managers know
EXIT_TOKEN = 77


def _error_description(err):
    try:
        return str(json.load(err).get("description", "")) if hasattr(err, "read") else ""
    except Exception:  # noqa: BLE001
        return ""


def main():
    logs.setup()                # [info] to stdout, [warn]/[error] to stderr, as launchd logs expect
    try:
        cfg = Config.from_env()
        scrub_secret_env()      # agents and their commands must not inherit the bot token
        app = App(cfg)
    except ConfigError as e:    # a wrong setting: exit 78, not restarted over and over
        print(str(e), file=sys.stderr, flush=True)
        raise SystemExit(EXIT_CONFIG) from None
    app.run()
