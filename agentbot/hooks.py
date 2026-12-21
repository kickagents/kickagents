"""Extension points the closed Pro package plugs into.

The core never asks "is there a license?". At startup it tries to import
`kickagents_pro`; Pro verifies its own key and, only if it is valid, registers its
features in the app's `Hooks`. With nothing registered the core runs as the free
edition. Hard limits are features whose code is absent here; soft limits (number
of projects, agents) are answered by `allows`, which asks Pro when it is present.
"""

from __future__ import annotations

import logging
from types import ModuleType
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .agent import Runner

logger = logging.getLogger(__name__)

# fn(app, chat_id, st, arg): a Pro command
CommandFn = Callable[[Any, int, Any, str], Any]
# fn(app, cbq, chat_id, st, data): a Pro button
CallbackFn = Callable[[Any, dict, int, Any, str], Any]

# Free-edition soft limits. Pro answers `allows` itself when it is active.
FREE_LIMITS: dict[str, int] = {
    "projects": 2,     # configured projects usable at once
    "agents": 1,       # agents usable in one chat (switching mid-chat is Pro)
    "free_navigation": 0,   # whole-disk navigation (TG_AGENT_FREE_NAVIGATION) is Pro
}


# Events the core emits (all receive `app` first):
#   startup(app)                               bot is about to poll
#   before_prompt(app, chat_id, st)            a new prompt is about to run
#   cancel(app, chat_id, st) -> bool           /cancel; True if Pro stopped something
#   text(app, chat_id, st, text) -> bool       plain text; True if Pro consumed it
#   limit_hit(app, chat_id, st, orig) -> bool  turn blocked by a usage limit
#   auth_failed(app, chat_id, st) -> bool      agent CLI is not logged in
EVENTS = ("startup", "before_prompt", "cancel", "text", "limit_hit", "auth_failed")


class Hooks:
    """What Pro registered. Every field is optional; defaults are the free edition."""

    def __init__(self) -> None:
        self.edition = "free"
        # agent.Runner subclass, e.g. one that detaches
        self.runner_cls: type[Runner] | None = None
        self.allows_fn: Callable[[str, int], bool] | None = None
        self.commands: dict[str, CommandFn] = {}            # "/name" -> fn
        self.callbacks: dict[str, CallbackFn] = {}          # callback_data prefix -> fn
        self.handlers: dict[str, list[Callable[..., Any]]] = {}   # event -> fns; see EVENTS
        self.help_lines: list[str] = []                     # extra /help lines for Pro commands
        # fn(text) -> text, applied before rendering a message
        self.text_transforms: list[Callable[[str], str]] = []

    def on(self, event: str, fn: Callable[..., Any]) -> None:
        if event not in EVENTS:
            raise ValueError(f"unknown hook event: {event}")
        self.handlers.setdefault(event, []).append(fn)

    def emit(self, event: str, *args: Any) -> bool:
        """Call every handler of `event`; return True if any returned truthy.
        A failing handler is logged and skipped, never raised into the core."""
        handled = False
        for fn in self.handlers.get(event, ()):
            try:
                handled = bool(fn(*args)) or handled
            except Exception as e:  # a Pro hook bug must not break the core
                logger.warning("pro hook %s: %s", event, e, exc_info=True)
        return handled

    def allows(self, feature: str, n: int) -> bool:
        """May the chat use `n` of `feature` (e.g. 3 projects)? Asks Pro when it is
        active; otherwise, or if Pro fails, applies FREE_LIMITS."""
        if self.allows_fn is not None:
            try:
                return bool(self.allows_fn(feature, n))
            except Exception as e:  # a Pro bug must not lock the user out
                logger.warning("pro allows(%s, %s): %s", feature, n, e, exc_info=True)
        return n <= FREE_LIMITS.get(feature, 0)


def load_pro(app: Any, importer: Callable[[], Any] | None = None) -> ModuleType | None:
    """Try to activate Pro on `app`. Returns the Pro module or None (free edition).
    `importer` exists for tests."""
    pro: Any
    try:
        if importer is not None:
            pro = importer()
        else:
            import kickagents_pro
            pro = kickagents_pro
    except ImportError:
        return None
    try:
        if pro.activate(app, app.hooks):
            app.hooks.edition = "pro"
            return pro
    except Exception as e:  # never fail startup over Pro
        logger.warning("Pro failed to activate, running the free edition: %s", e,
                       exc_info=True)
    app.hooks.__init__()                          # drop anything half-registered
    return None
