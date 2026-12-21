"""Diagnostics output: every module logs to `logging.getLogger(__name__)`; `setup()` is
called once by `app.main()`.

The output looks as it did when these lines were prints, so launchd, systemd and
`bin/supervise.py` logs keep their shape: `[info] ...` on stdout, `[warn] ...` and
`[error] ...` (with the traceback, when there is one) on stderr, flushed per line. Every
line goes through `redact.redact`, so a token inside an exception text never reaches a
log file. Without `setup()` (unit tests, a library user) the package logs nowhere: the
NullHandler in `agentbot/__init__.py` keeps Python's last-resort printer quiet.
"""

from __future__ import annotations

import logging
import sys
from typing import IO

from . import redact

LOGGER = "agentbot"
_SHORT = {"DEBUG": "debug", "INFO": "info", "WARNING": "warn", "ERROR": "error",
          "CRITICAL": "fatal"}


class _Formatter(logging.Formatter):
    """`[warn] message`, then the traceback if any; secrets masked."""

    def format(self, record: logging.LogRecord) -> str:
        record.short = _SHORT.get(record.levelname, record.levelname.lower())
        return redact.redact(super().format(record))


class _StdStream(logging.StreamHandler):
    """Writes to whatever sys.stdout / sys.stderr is at the time of the record (tests and
    the supervisor may swap them), never to a stream object captured at setup."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name

    @property
    def stream(self) -> IO[str]:
        return getattr(sys, self._name)

    @stream.setter
    def stream(self, value: IO[str]) -> None:
        pass                                   # StreamHandler.__init__ sets it: ignore


class _Below(logging.Filter):
    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.level


def setup(level: int = logging.INFO) -> logging.Logger:
    """Route the package's records to stdout (below WARNING) and stderr. Safe to call
    again: it replaces the handlers it added before."""
    log = logging.getLogger(LOGGER)
    for h in list(log.handlers):
        if getattr(h, "_kickagents", False):
            log.removeHandler(h)
    fmt = _Formatter("[%(short)s] %(message)s")
    out = _StdStream("stdout")
    out.addFilter(_Below(logging.WARNING))
    err = _StdStream("stderr")
    err.setLevel(logging.WARNING)
    for h in (out, err):
        h.setFormatter(fmt)
        h._kickagents = True                   # type: ignore[attr-defined]
        log.addHandler(h)
    log.setLevel(level)
    log.propagate = False
    return log
