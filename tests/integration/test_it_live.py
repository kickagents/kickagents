"""Live tier (opt-in): the real bot with the REAL agent CLIs, one tiny prompt each, to catch
CLI output-format changes the fakes cannot. Costs a few cached tokens per agent.

    KICKAGENTS_LIVE=1 python3 -m unittest tests.integration.test_it_live -v
    KICKAGENTS_LIVE=claude,codex ...      # only some agents
    KICKAGENTS_LIVE=claude KICKAGENTS_LIVE_K=3 ...   # + pass^3 (CORE-E2E-26)

Cheapest settings: Claude with --model haiku, Cursor with gpt-5.4-nano, Codex with low
reasoning effort. Agents whose CLI is not installed or not logged in are skipped.

pass^k (CORE-E2E-26, nightly at most, not a PR gate): k runs per agent of "create a file,
then answer"; every run must deliver both (pass^k, not pass@k), and Claude's summed
`total_cost_usd` must stay under KICKAGENTS_LIVE_MAX_USD (default 0.10). Each wrapper keeps
a copy of the CLI's stream, which is where the cost is read from.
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


CHEAP = {"claude": ["--model", "haiku"], "cursor": ["--model", "gpt-5.4-nano-low"]}


def _wrapper(tmp, name, real):
    """A thin wrapper that forces the cheapest settings, keeps a copy of the stream
    (streams-<name>.jsonl) and execs the real CLI. The flags go before `--`: after it they
    would be read as part of the prompt."""
    path = os.path.join(tmp, f"live-{name}")
    tee = f'exec > >(tee -a "{tmp}/streams-{name}.jsonl")\n'
    if name == "codex":
        # flags must come before the prompt (the last argument)
        body = ('last="${@: -1}"; set -- "${@:1:$(($#-1))}"\n'
                f'{tee}exec "{real}" "$@" -c \'model_reasoning_effort="low"\' "$last"\n')
    else:
        extra = " ".join(CHEAP[name])
        body = (f'extra=({extra}); args=(); put=0\n'
                'if [[ "${1:-}" == acp ]]; then put=1; fi   # ACP: the bridge sets the model\n'
                'for a in "$@"; do\n'
                '  if [[ "$a" == -- && $put -eq 0 ]]; then args+=("${extra[@]}"); put=1; fi\n'
                '  args+=("$a")\n'
                'done\n'
                'if [[ $put -eq 0 ]]; then args+=("${extra[@]}"); fi\n'
                f'{tee}exec "{real}" "${{args[@]}}"\n')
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


K = int(os.environ.get("KICKAGENTS_LIVE_K", "0") or 0)
MAX_USD = float(os.environ.get("KICKAGENTS_LIVE_MAX_USD", "0.10"))


@unittest.skipUnless(LIVE and K > 0, "pass^k is opt-in: KICKAGENTS_LIVE=... KICKAGENTS_LIVE_K=3")
class LivePassK(Live):
    """CORE-E2E-26: k runs per agent; every run must create the file and deliver the answer."""

    def _passk(self, agent):
        if agent not in self.available:
            self.skipTest(f"{agent} CLI not installed or not selected")
        self.activate(agent)
        for i in range(K):
            name = f"passk-{agent}-{i}.txt"
            self.ask(f"Create a file named {name} in the current folder containing exactly the "
                     f"word OK, then reply with exactly DONE-{i} and nothing else.",
                     f"DONE-{i}", timeout=240)
            with open(os.path.join(self.bot.project, name), encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "OK", f"run {i}: wrong file content")
        if agent == "claude":
            cost = 0.0
            import json
            with open(os.path.join(self._wtmp, "streams-claude.jsonl"), encoding="utf-8") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("type") == "result":
                        cost += float(event.get("total_cost_usd") or 0)
            print(f"\n  claude pass^{K}: total_cost_usd {cost:.4f} (limit {MAX_USD})")
            self.assertLess(cost, MAX_USD, "the runs cost more than the limit")

    def test_claude(self):
        self._passk("claude")

    def test_codex(self):
        self._passk("codex")

    def test_cursor(self):
        self._passk("cursor")
