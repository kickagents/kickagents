# Changelog

All notable changes to the open core are listed here. Versions follow
[Semantic Versioning](https://semver.org/); the format follows
[Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

- License: the core is Fair Source, FSL-1.1-MIT (each release becomes MIT two years after
  it ships). It replaces MIT before the repository goes public. README states that free
  features never move to Pro.
- Install: `kickagents` command (`bin/kickagents`: setup, start, stop, restart, status,
  version) and a Homebrew formula in `packaging/homebrew/` for the kickagents/tap tap. The
  one-line installer at kickagents.com/install checks SHA256SUMS and asks for Apple's
  Command Line Tools before touching python3.
- Menu bar icon: the kickagents mark instead of a paper plane.

## [0.1.0] - 2026-12-03

First release of the open core.

- Integration tests (`tests/integration/`): the real bot process against a local fake Bot API
  server and fake agent CLIs, 34 scenarios, no network or tokens; opt-in live tier with the
  real CLIs (`KICKAGENTS_LIVE=1`). CI also runs on macOS. `.githooks/pre-push` runs the suite.
- `TG_AGENT_API_BASE`: point the bot at a self-hosted Bot API server (default Telegram's).
- Fix: a line the agent printed right before a long silent step stayed hidden for up to 2 minutes;
  it now shows up after the flush interval (3 s).
- Security: secrets are masked on the whole reply before it is split into messages (a long
  private key could leak in part across two messages); agent CLIs no longer inherit the bot
  token from the environment.
- Fix: one request per chat even when an album or a long split message races a quick text;
  /cancel during attachment download or CLI start really stops the turn.
- Security: Pro builds are verified before they run: a manifest signed offline with a pinned
  release key (primary + backup), matching archive, no downgrade, `https` only. The Pro folder
  is searched after the standard library. Setup and `/diag` no longer claim the folder list is
  a sandbox.
- Code layout: `backends/` package (one file per agent), `app.py` split into `commands.py`,
  `intake.py` and `menus.py`, `agentbot/pro_api.py` as the Pro contract, `pyproject.toml` and
  `python3 -m agentbot`.

### Added

- Drive Claude Code (`claude`), Cursor (`cursor-agent`) or Codex (`codex`) from your own
  Telegram bot. The official CLIs run unmodified on your machine with your own logins.
- Long polling: outbound HTTPS only, no open port, no tunnel, no kickagents server in the
  path of prompts, code or answers.
- Live progress: tool calls, edits and the answer stream into the chat as they happen.
- Background tasks keep the chat busy until they finish; `/cancel` stops the running request.
- Usage limits are reported ("limit reached, resend later").
- Projects: the bot works only inside the folders in `TG_AGENT_PROJECTS` (up to 2 in the
  free edition). Safe by default: with no projects no agent runs until you pick folders.
- Attachments: photos, documents, videos and voice messages are handed to the agent (the
  caption becomes the prompt). Files the agent creates are sent back to the chat.
- Phone formatting: Markdown, message splitting that keeps code blocks intact.
- Secret masking: tokens, API keys and passwords in outgoing text are shown as `[hidden]`.
- Installer (`install.sh`): checks Python and the agent CLIs, verifies the bot token with
  Telegram, saves `secrets.env` (`chmod 600`), applies the kickagents name, avatar, texts
  and command menu (`--brand`, `--no-brand`), and starts a macOS LaunchAgent or a Linux
  `systemd --user` service.
- Pairing by a one-time link: the account that opens it becomes the bot's only owner.
- Setup in Telegram (`/setup`): pick the agent and the project folders with buttons.
- `/diag`: a setup report (versions, logins, folders, file modes) that is safe to share.
- `start.sh`: run in a terminal or as a macOS LaunchAgent (`terminal`, `daemon`, `stop`,
  `restart`, `status`), with an optional macOS menu bar indicator.
- Optional agent sandboxes for Cursor and Codex (`TG_AGENT_SANDBOX=1`) and Claude `plan`
  mode (`TG_AGENT_CLAUDE_PERMISSION_MODE`).
- Pro hook points (`agentbot/hooks.py`) and `/license <key>`, which downloads the separate
  Pro package. The core never checks a license itself.
- Stdlib-only Python 3.8+, with a hermetic unit and end-to-end test suite.
