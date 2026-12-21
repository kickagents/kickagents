"""kickagents: drive Claude Code / Cursor / Codex from Telegram."""

import logging as _logging

__version__ = "0.2.0"

# A library logs nowhere until the app sets up output (agentbot.logs.setup in app.main):
# this keeps Python's last-resort printer from writing warnings into a host's stderr.
_logging.getLogger(__name__).addHandler(_logging.NullHandler())
