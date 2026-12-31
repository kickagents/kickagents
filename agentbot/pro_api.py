"""The part of the open core that the closed Pro package may use, and nothing else.

Pro imports core names from here instead of reaching into module internals. Renaming or
removing anything listed here breaks Pro builds that users already have: keep the name, or
ship a matching Pro first. tests/test_pro_api.py checks that every name still exists.
Extension points (commands, buttons, events, runner class) are registered in hooks.py.
"""

from . import agent, approvals, backends, hooks, navigation, oscompat, pro_download, redact, render
from .agent import Runner
from .agent import _reap as reap
from .backends import Backend, ClaudeBackend, CodexBackend, CursorBackend, Sink
from .backends import _codex_model_info as codex_model_info
from .backends import _split_model_effort as split_model_effort
from .navigation import _project_by_name as project_by_name
from .navigation import enter_dir, is_allowed_path, is_hidden, project_for_path, project_root
from .pro_download import _get as http_get

__all__ = [
    "APP_ATTRIBUTES", "APP_METHODS", "TELEGRAM_METHODS",
    "Backend", "ClaudeBackend", "CodexBackend", "CursorBackend", "Runner", "Sink",
    "agent", "approvals", "backends", "codex_model_info", "enter_dir", "hooks", "http_get",
    "is_allowed_path", "is_hidden", "navigation", "oscompat", "pro_download",
    "project_by_name", "project_for_path", "project_root", "reap", "redact", "render",
    "split_model_effort",
]

# Attributes and methods of the running App object that Pro uses.
APP_ATTRIBUTES = ("cfg", "tg", "store", "persist", "hooks")
APP_METHODS = ("audit", "set_menu_for", "_spawn", "_cancel_running", "_edit_callback_message",
               "_ensure_backend_choice", "_start_resume_action", "_claim")
TELEGRAM_METHODS = ("send", "send_markup", "send_document", "answer_cbq", "edit_message",
                    "delete_message", "call")
