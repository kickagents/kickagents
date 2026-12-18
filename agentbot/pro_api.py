"""The part of the open core that the closed Pro package may use, and nothing else.

Pro imports core names from here instead of reaching into module internals. Renaming or
removing anything listed here breaks Pro builds that users already have: keep the name, or
ship a matching Pro first. tests/test_pro_api.py checks that every name still exists.
Extension points (commands, buttons, events, runner class) are registered in hooks.py.
"""

from . import agent, backends, hooks, navigation, oscompat, pro_download, redact, render  # noqa: F401
from .agent import Runner, _reap as reap  # noqa: F401
from .backends import (Backend, ClaudeBackend, CodexBackend, CursorBackend, Sink,  # noqa: F401
                       _codex_model_info as codex_model_info,
                       _split_model_effort as split_model_effort)
from .navigation import (_project_by_name as project_by_name, enter_dir,  # noqa: F401
                         is_allowed_path, is_hidden, project_for_path, project_root)
from .pro_download import _get as http_get  # noqa: F401

# Attributes and methods of the running App object that Pro uses.
APP_ATTRIBUTES = ("cfg", "tg", "store", "persist", "hooks")
APP_METHODS = ("audit", "set_menu_for", "_spawn", "_cancel_running", "_edit_callback_message",
               "_ensure_backend_choice", "_start_resume_action", "_claim")
TELEGRAM_METHODS = ("send", "send_markup", "send_document", "answer_cbq", "edit_message",
                    "delete_message", "call")
