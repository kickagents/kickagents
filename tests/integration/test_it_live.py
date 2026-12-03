"""Live tier (opt-in): the real bot with the REAL agent CLIs, one tiny prompt each, to catch
CLI output-format changes the fakes cannot. Costs a few cached tokens per agent.

    KICKAGENTS_LIVE=1 python3 -m unittest tests.integration.test_it_live -v
    KICKAGENTS_LIVE=claude,codex ...      # only some agents

Cheapest settings: Claude with --model haiku, Codex with low reasoning effort, Cursor on
its default (auto). Agents whose CLI is not installed or not logged in are skipped.
"""

import os
import shutil
import stat
import unittest

from .harness import BotProcess, BotTestCase

LIVE = os.environ.get("KICKAGENTS_LIVE", "")
WANT = {"claude", "codex", "cursor"} if LIVE in ("1", "all") else set(filter(None, LIVE.split(",")))
PROMPT = "Reply with exactly the word PONG and nothing else. Do not use any tools."


def _real(name):
    env = {"claude": "TG_AGENT_CLAUDE_BIN", "codex": "TG_AGENT_CODEX_BIN", "cursor": "TG_AGENT_CURSOR_BIN"}[name]
    exe = {"claude": "claude", "codex": "codex", "cursor": "cursor-agent"}[name]
    cand = [os.environ.get(env, ""), shutil.which(exe) or ""]
    if name == "cursor":
        cand.append(os.path.expanduser("~/.local/bin/cursor-agent"))
    return next((c for c in cand if c and os.access(c, os.X_OK)), "")


def _wrapper(tmp, name, real):
    """A thin wrapper that forces the cheapest settings and execs the real CLI."""
    path = os.path.join(tmp, f"live-{name}")
    if name == "claude":
        body = f'exec "{real}" "$@" --model haiku\n'
    elif name == "codex":
        # flags must come before the prompt (the last argument)
        body = ('last="${@: -1}"; set -- "${@:1:$(($#-1))}"\n'
                f'exec "{real}" "$@" -c \'model_reasoning_effort="low"\' "$last"\n')
    else:
        body = f'exec "{real}" "$@"\n'
    with open(path, "w") as f:
        f.write("#!/usr/bin/env bash\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


@unittest.skipUnless(LIVE, "live tier is opt-in: KICKAGENTS_LIVE=1")
class Live(BotTestCase):
    @classmethod
    def setUpClass(cls):
        bins = {}
        import tempfile
        cls._wtmp = tempfile.mkdtemp(prefix="kickagents-live-")
        for name in ("claude", "codex", "cursor"):
            real = _real(name)
            if name in WANT and real:
                bins[name] = _wrapper(cls._wtmp, name, real)
        cls.available = bins
        cls.bot = BotProcess({"TG_AGENT_STREAM_FLUSH_SEC": "1"}, agent_bins=bins).start()
        cls.tg = cls.bot.tg
        import itertools
        cls._ids = itertools.count()

    @classmethod
    def tearDownClass(cls):
        cls.bot.close()
        shutil.rmtree(cls._wtmp, ignore_errors=True)

    def _pong(self, agent):
        if agent not in self.available:
            self.skipTest(f"{agent} CLI not installed or not selected")
        self.activate(agent)
        self.ask(PROMPT, "PONG", timeout=180)
        self.assertNotIn("Request interrupted", self.text())
        self.say("/whoami")
        self.expect("session: ")
        self.assertNotIn("session: (new)", self.text(), "real CLI returned no session id")

    def test_claude(self):
        self._pong("claude")

    def test_codex(self):
        self._pong("codex")

    def test_cursor(self):
        self._pong("cursor")


