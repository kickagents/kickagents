"""Backend adapters: one class per agent (Claude Code, Cursor, Codex).

Each backend localizes everything agent-specific - argv construction, streaming
event parsing and the reply footer - behind a common `Backend` interface, so the
generic runner (agent.py) and the command handlers dispatch polymorphically
instead of branching on the backend name. Model lists, session history, usage and
limits are Pro: `kickagents_pro.agent_data` installs them onto these classes; the
`Backend` defaults below are the free-edition answers.
"""

from .base import (Backend, Sink, _cmd_block, _context_line, _emit_tool, _note_paths,  # noqa: F401
                   _short_input, _split_model_effort, _usage_input_tokens, _window_from_name,
                   is_auth_error, is_limit_answer, is_limit_text)
from .claude import ClaudeBackend  # noqa: F401
from .codex import CodexBackend, _codex_config_value, _codex_model_info  # noqa: F401
from .cursor import CursorBackend  # noqa: F401

import subprocess  # noqa: E402,F401  (tests patch backends.subprocess.run)

REGISTRY = {b.name: b for b in (ClaudeBackend(), CursorBackend(), CodexBackend())}


def get(name):
    return REGISTRY.get(name) or REGISTRY["claude"]
