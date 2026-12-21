"""Backend adapters: one class per agent (Claude Code, Cursor, Codex).

Each backend localizes everything agent-specific - argv construction, streaming
event parsing and the reply footer - behind a common `Backend` interface, so the
generic runner (agent.py) and the command handlers dispatch polymorphically
instead of branching on the backend name. Model lists, session history, usage and
limits are Pro: `kickagents_pro.agent_data` installs them onto these classes; the
`Backend` defaults below are the free-edition answers.
"""

import logging
import subprocess  # noqa: F401  (the Pro tests patch backends.subprocess.run)

from .base import (  # noqa: F401
    Backend,
    Sink,
    _cmd_block,
    _context_line,
    _emit_tool,
    _note_paths,
    _short_input,
    _split_model_effort,
    _usage_input_tokens,
    _window_from_name,
    is_auth_error,
    is_limit_answer,
    is_limit_text,
)
from .claude import ClaudeBackend
from .codex import CodexBackend, _codex_config_value, _codex_model_info  # noqa: F401
from .cursor import CursorBackend

REGISTRY = {b.name: b for b in (ClaudeBackend(), CursorBackend(), CodexBackend())}


logger = logging.getLogger(__name__)
_warned: set = set()


def get(name):
    """The backend called `name`. An unknown name (a damaged state file, a typo) falls back
    to Claude, as before, but says so in the log once per name."""
    backend = REGISTRY.get(name)
    if backend is None:
        if name not in _warned:
            _warned.add(name)
            logger.warning("unknown agent %r: using Claude", name)
        backend = REGISTRY["claude"]
    return backend
