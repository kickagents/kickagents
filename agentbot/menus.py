"""Help text and the Telegram command menu (shared by the app and its command handlers)."""

import time
from datetime import datetime

from . import diag
from .telegram import Telegram


HELP = (
    "🤖 **Coding agents over Telegram**\n\n"
    "Open /menu to pick a project and agent with buttons, then just type the task.\n\n"
    "**Home**\n"
    "/menu - project, agent, session, settings\n\n"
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


# The menu stays short: everything else is a button on the /menu panel. Hidden commands
# (/stop, /whoami, /setup, /claude, /cd ...) still work when typed, or via TG_AGENT_MENU.
DEFAULT_MENU_ORDER = (
    "menu", "new", "cancel", "project", "cd", "ls", "resume", "model", "limits", "bg",
    "login", "diag", "license", "help",
)


MENU_DESCRIPTIONS = {
    "menu": "Home: project, agent, settings",
    "license": "Pro key: show or set",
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
    "cd": "Folders: go anywhere allowed",
    "pwd": "Where am I now",
    "ls": "Browse files and folders",
    "cat": "Show file contents",
    "claude": "Switch to Claude",
    "cursor": "Switch to Cursor",
    "codex": "Switch to Codex",
}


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
