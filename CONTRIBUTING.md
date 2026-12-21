# Contributing to kickagents

Thanks for helping. kickagents is a small open core: bug reports, fixes, tests and docs
are all welcome. Pro features live in a separate closed package and do not land here,
not even behind a flag.

## Before you start

- Read the code map below. Pro plugs in only through `agentbot/hooks.py` and the names
  listed in `agentbot/pro_api.py`; keep both stable.
- For anything bigger than a small fix, open an issue or a Discussion first so we can
  agree on the approach.

## Code map

| Path | What |
|---|---|
| `agentbot/app.py` | Wiring, shared chat-state helpers, startup notices, the poll loop |
| `agentbot/commands.py` | Commands and inline buttons (/claude, /new, /cancel, projects) |
| `agentbot/intake.py` | Incoming messages: albums, split long texts, attachments, one request per chat |
| `agentbot/menus.py` | Help text and the Telegram command menu |
| `agentbot/agent.py` | Runs one agent turn: the CLI process, streaming, the watchdog |
| `agentbot/backends/` | One adapter per agent (`claude.py`, `codex.py`, `cursor.py`) on `base.py` |
| `agentbot/telegram.py` | Bot API transport (stdlib `urllib`), secret masking on the way out |
| `agentbot/render.py` | Markdown to Telegram HTML, splitting long messages (pure, no I/O) |
| `agentbot/config.py` | The only place that reads environment variables |
| `agentbot/navigation.py` | Project allowlist and folder navigation |
| `agentbot/wizard.py` | Pairing the owner and the setup flow in Telegram |
| `agentbot/hooks.py`, `agentbot/pro_api.py` | How the closed Pro package plugs in, and the only core names it may use |
| `agentbot/helpers/` | Programs the bot starts: the approvals MCP server, the Cursor (ACP) and Codex (app-server) bridges |
| `bin/bot.py`, `install.sh`, `start.sh` | Entry point, installer, start/stop (macOS launchd) |
| `tests/`, `tests/integration/` | Unit tests; the real bot against a fake Bot API and fake agent CLIs |

Run it from the repo root with `python3 -m agentbot` (same as `bin/bot.py`).

## Run the tests

From the repo root:

```bash
python3 -m unittest discover -s tests
```

The suite is stdlib `unittest` and hermetic: a fake Telegram transport and a fake
`Popen` drive the real runner and backends, so no network, bot token or agent CLI is
needed. It includes integration tests (`tests/integration/`): the real bot runs as a
subprocess against a local fake Bot API server and fake `claude` / `codex` /
`cursor-agent` executables, so whole conversations are checked without spending tokens.
CI runs everything on Linux, macOS and Windows (`.github/workflows/ci.yml`) with the
strict flags of `tests/run.sh` (dev mode, `ResourceWarning` as error); run that locally
before a push.

Optional live check with the real agent CLIs (one tiny prompt each, a few tokens):

```bash
KICKAGENTS_LIVE=1 python3 -m unittest tests.integration.test_it_live -v
```

Run the suite before every push automatically: `git config core.hooksPath .githooks`.

Lint and type check (dev tools only, settings in `pyproject.toml`; CI runs both):

```bash
python3 -m pip install ruff mypy    # in a virtualenv, never into the bot's Python
ruff check . && mypy
```

The public seams (`pro_api`, `hooks`, `backends/base`, `telegram`, `config`) are fully
annotated and checked with `disallow_untyped_defs`; add hints to any function you change.

Every behaviour change needs a test. Prefer the fake Telegram / fake `Popen` pattern
over mocks.

## Rules

- **Standard library only.** No pip dependencies, ever. Networking is `urllib`, JSON is
  `json`, concurrency is `threading`.
- **Python 3.9+.** Use `from __future__ import annotations` for `str | None` hints; no
  3.10+ only syntax at runtime. 3.9 is past its upstream end of life; it stays supported
  because it is the `python3` that macOS ships with the Command Line Tools, and is dropped
  once that one is newer.
- **English only** in code, comments, log lines and user-facing strings.
- **No secrets** in code, tests, logs or issues. `secrets.env` and `*.state.json` are
  git-ignored; keep it that way.
- **No telemetry** and no new network calls besides Telegram, the agent CLIs and the
  documented Pro download path.
- **No new code that reads agent credentials.** Logins stay with the agent CLIs.

## Style

- Match the surrounding code: small pure functions, one responsibility per module,
  comments that explain *why*.
- Formatting belongs in `agentbot/render.py` (pure, no I/O). Settings are read only in
  `agentbot/config.py`.
- OS-specific calls (process groups, signals, `sys.platform`, `fcntl`/`msvcrt`,
  `launchctl`, `taskkill`, ...) belong in `agentbot/oscompat.py`; `tests/test_os_fence.py`
  fails on new ones anywhere else.
- New config knobs go in the README and `templates/secrets.env.example`. New commands go
  in `app.py` menus and `config._parse_menu_commands`.
- No em dashes in code, comments, docs or commit messages. Use a hyphen, a colon or a
  new sentence.
- Short imperative commit subjects, one logical change per commit. Keep PR descriptions
  short. Fixes after review go as new commits on top.

## Pull request checklist

- `python3 -m unittest discover -s tests` is green, with new tests for your change.
- Standard library only, English only, Python 3.9+ compatible, no secrets.
- README and `templates/secrets.env.example` updated if you added config or commands.
- No Pro feature code in the core.

## Security issues

Do **not** open a public issue for a vulnerability. Follow
**[SECURITY.md](SECURITY.md#reporting-a-vulnerability)** and report it privately.

## License

By contributing you agree that your contribution is licensed under the license of the
core, FSL-1.1-MIT (see [LICENSE](LICENSE)), including its conversion to MIT two years after
each release.

By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
