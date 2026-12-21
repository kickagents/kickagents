"""Helper programs the bot starts as child processes.

- `approval_mcp.py`: the stdio MCP server Claude Code asks for permissions (approvals.py);
- `acp_bridge.py`: Cursor over ACP with live approvals (backends/cursor.py);
- `codex_bridge.py`: Codex over its app-server with live approvals (backends/codex.py).

They live inside the package so a `pip install` ships them too, and they are started by
file path with the bot's own interpreter (`[sys.executable, path(name)]`), which works the
same from a source checkout, the release tarball and site-packages.
"""

from __future__ import annotations

import os

HERE = os.path.dirname(os.path.abspath(__file__))
NAMES = ("approval_mcp", "acp_bridge", "codex_bridge")


def path(name: str) -> str:
    """The absolute path of helper `name` (one of NAMES)."""
    if name not in NAMES:
        raise ValueError(f"unknown helper: {name}")
    return os.path.join(HERE, name + ".py")
