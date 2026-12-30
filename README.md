<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/lockup-dark.svg">
    <img src="assets/brand/lockup-light.svg" alt="kickagents" height="64">
  </picture>
</h1>

**Kick your AI coding agents from Telegram.** Claude Code, Cursor and Codex run on
*your* computer; you give them tasks, watch them work and get the results on your phone.

<p align="center">
  <img src="assets/demo.gif" width="800" alt="Demo: a task sent from the phone in Telegram at a dinner table; the coding agent runs on the computer and replies with the fix and passing tests">
</p>

<!-- OWNER: once the repo is public, you can also drag an MP4 (e.g. the 35 s promo) into the
     README editor on github.com. GitHub uploads it and renders it as an inline video player. -->

- **Your bot, your token, your machine.** You create your own Telegram bot in two
  minutes. Your prompts, code and answers never pass through a kickagents server,
  because there isn't one in the path. Nothing to breach on our side, nothing to shut down.
- **No open ports.** The bot long-polls Telegram: outbound HTTPS only, no tunnel.
- **The official CLIs, your own logins.** kickagents runs the unmodified `claude`,
  `cursor-agent` and `codex`, logged in with your own accounts. It never stores or
  forwards your agent credentials.
- **Zero dependencies.** Pure Python standard library. Read it all in an afternoon.

> New here? **[docs/QUICKSTART.md](docs/QUICKSTART.md)**. Stuck?
> **[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)**.
> Working on the code? Read **[CONTRIBUTING.md](CONTRIBUTING.md)** first.
> Security model: **[SECURITY.md](SECURITY.md)**. Compared with Remote Control, Channels,
> Happy and Omnara: **[docs/COMPARISON.md](docs/COMPARISON.md)**.

## Free and Pro

| | Free | Pro |
|---|---|---|
| Agents | One of Claude Code, Cursor, Codex (your choice) | All three, switch in the middle of a chat |
| Live progress | Streams tool calls, edits and the answer as they happen | Same |
| Long tasks | Background tasks keep the chat busy until they finish | **Background tasks free the chat** and report back when done |
| Usage limits | "Limit reached, resend later" | **Continues automatically** when the limit resets |
| Agent login expired | Log in again at the computer | **Log in from the phone** |
| Projects | Up to 2 | Unlimited, plus `/cd` `/ls` `/cat` browsing and file downloads |
| Models and history | Default model, current session | `/model` and effort picker, `/resume` past sessions |
| Phone formatting | Markdown, safe message splitting | Tables as cards, pretty JSON, footer with context and plan limits, `/limits` |

**In short: Free works while you're on it. Pro works without you.** Start a refactor in the
evening, let the agent wait out a usage limit at night, read the result in the morning.

Pro is a separate package (`kickagents_pro`) with a license key bound to your Telegram
account, with a 7-day trial from [@kickagents_bot](https://t.me/kickagents_bot) (trial, purchase
with Telegram Stars, your key). Send the key to your bot with `/license <key>`: Pro turns on
at once, no restart. The key is checked on your computer (a signature). Once a day, and after
each start, Pro sends that key to the license server for a fresh one and asks whether a newer
Pro build exists (SECURITY.md lists exactly what is sent): keys last 7 days (2 days for a Team
member), so without a connection Pro works up to 7 days (up to 2 for a Team member) and then
pauses until the server answers again. When Pro is off the bot keeps working as the free edition. The bot finds Pro through
`KICKAGENTS_PRO_PATH` or a `pro/` folder next to it; the first `/license <key>` downloads
it there for your Python version and platform.

**Promise:** a feature that is free today stays free. Nothing moves from Free to Pro, and
the free edition gets no artificial limits added later.

## Requirements

- macOS or Linux with **Python 3.9+**.
- A Telegram account.
- At least one agent CLI installed and logged in:
  - **Claude Code:** `claude` on PATH (subscription or API key).
  - **Cursor:** `cursor-agent` on PATH, `cursor-agent login`.
  - **Codex:** `codex` on PATH, `codex login`.

On **Windows 10 or 11**: Python 3.9+ (`winget install Python.Python.3.13`, or
[python.org](https://www.python.org/downloads/windows/)) and the built-in PowerShell; no
Administrator rights needed.

## Setup (5 minutes)

1. **Create your bot:** message [@BotFather](https://t.me/BotFather), send `/newbot`,
   copy the token. This is *your* bot: only you in it, and its name and avatar stay yours to change.
2. **Install** with one command (macOS or Linux):
   ```bash
   curl -fsSL https://kickagents.com/install | bash
   ```
   or with Homebrew:
   ```bash
   brew install kickagents/tap/kickagents && kickagents setup
   ```
   or from a clone of this repository: `./install.sh`. The one-line installer downloads
   the latest release into `~/kickagents`, checks it against the release's `SHA256SUMS`
   and runs `install.sh` ([read it first](https://kickagents.com/install)). On a Mac
   without Apple's Command Line Tools (they include Python 3) it opens their installer.

   **On Windows**, in a normal (not Administrator) PowerShell window:
   ```powershell
   irm https://kickagents.com/install.ps1 | iex
   ```
   It downloads the latest release into `%LOCALAPPDATA%\kickagents`, checks it against
   `SHA256SUMS` and runs `install.ps1` ([read it first](https://kickagents.com/install.ps1)).
   From a download or clone of this repository run it yourself:
   `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1`.

   `install.sh` checks Python and your agent CLIs, asks for the bot token (and verifies it with
   Telegram), saves everything to `secrets.env` (`chmod 600`) and starts the bot in the
   background: a LaunchAgent on macOS, a `systemd --user` service on Linux.
   `install.ps1` does the same on Windows and starts the bot through the scheduled task
   `kickagents` (at every login, no admin rights). It also gives your bot the kickagents
   name, avatar, description, about text and command menu. Change any of it later in
   @BotFather; reapply it with `./install.sh --brand`, or skip it with
   `./install.sh --no-brand` (Windows: `install.ps1 -Brand`, `-NoBrand`).
3. **Open the link it prints** on your phone and press Start. The link carries a
   one-time pairing code: the account that opens it becomes the bot's only owner.
4. **Finish in Telegram:** pick your agent and the project folders with buttons (found
   git repositories are suggested, or send any path). Done, send a task.

Change the agent or folders later with `/setup`. Something not working? `/diag` sends a
report (versions, logins, folders, permissions) that is safe to share with support.
Common failures and fixes: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

Prefer manual setup? Copy `templates/secrets.env.example` to `secrets.env`, fill in
`TG_BOT_TOKEN`, `TG_ALLOWED_USER_IDS` and `TG_AGENT_PROJECTS`, and run `./start.sh`.

Prefer to have it set up for you (Mac or a VPS that runs 24/7)? A done-for-you setup is
available; see the contacts below.

## The macOS app

The installer also builds `~/Applications/kickagents.app` on your Mac (no download, so
macOS opens it without warnings). It lives in the menu bar: the bot's status, Start, Stop and
Restart, first-time setup with a QR code for your phone, the logs (tokens masked) and "Open
at login". The bot runs in the background with or without it; you work with the agents in
Telegram. Rebuild it any time with `bin/build-macos-app.sh`.

## Approvals

Claude asks you in Telegram before a tool call its permission rules would block: Allow,
Deny, or "Always allow" that kind of call in this project. Like Claude Code, a rule covers
one program: "Always" on `ls -la && make test` allows `ls` and `make test`, and a later
`ls && rm -rf x` still asks, because `rm` was never allowed. Commands with `$(...)`,
backticks or file redirections are asked every time. "Always" means always, as in Claude
Code: a rule for `bash`, `python3` or `npm run` allows every later call of that program,
so use it for programs you trust. Git rules name the subcommand: `git -C ~/p status`
allows `git status`, not every git command. File tools are allowed per folder:
"Always" on reading `~/proj/a.py` allows reading in `~/proj` and its subfolders, not
anywhere on the Mac. Files you send the bot are saved to `~/.telegram-agent-bot-files`,
and Claude reads them without asking. Cursor asks the same way while it
runs (the bot talks to it over the Agent Client Protocol), so Allow continues the same run.
Codex asks the same way too (over `codex app-server`). Cursor chats started before this
mode keep the old way: what was skipped is listed after the run, with "Allow and continue".

Setup asks which you prefer, and ⚙️ Settings → 🛡 Permissions switches it later: "Ask me"
(the default) or "Allow everything", where every agent runs without asking (Claude in
`bypassPermissions` mode, Cursor with `--force`, Codex with full access). In `secrets.env`
that is `TG_AGENT_APPROVALS=0`.

## Chat commands

You rarely need to type them. Four quick buttons sit under the text field (🏠 Menu,
🆕 New session, 📂 Folders or 📁 Projects, ⏹ Stop; `TG_AGENT_KEYBOARD=0` hides them), and
`/menu` (or `/start`) opens a panel with buttons for the project, the agent, folders, a new
session, settings, diagnostics and help. After that just type the
task; if no agent is active yet, the bot starts a new session (or asks for the missing
project or agent with buttons and then runs the task, no retyping). The commands below stay
as shortcuts.

Folders and Files show folders that start with a dot (`.github`, `.claude`) and leave out
only clutter: `.git`, `.DS_Store`, `__pycache__`, `node_modules`. Change the list with
`TG_AGENT_HIDE` in `secrets.env`, e.g. `TG_AGENT_HIDE=".* build"` hides every dot name and
`build`, and an empty value shows everything.

Free:

- `/menu` the button panel · `/project` choose a project
- `/claude` `/cursor` `/codex` pick the agent
- `/new` new conversation · `/cancel` stop the running request · `/stop` deactivate the agent
- `/setup` agent and folders · `/diag` setup report · `/license` Pro key · `/whoami` status · `/help`

Pro adds: `/resume` `/model` `/limits` `/bg` `/continue` `/login` `/cd` `/pwd` `/ls` `/cat`.

Send a photo, document, video or voice message and it is handed to the agent (the caption
becomes the prompt). Files the agent creates are sent back to the chat.

## Projects

Set `TG_AGENT_PROJECTS` to the exact folders the bot may use:

```bash
export TG_AGENT_PROJECTS="api=$HOME/work/api;web=$HOME/work/web"
```

Entries are separated by `;`, each is `name=/absolute/path` or a bare path. The bot only
works inside these folders and their subfolders. **Safe by default:** with no projects
the bot runs no agent at all until you pick folders (`/setup`).

Free navigation over the whole disk is an explicit Pro opt-in
(`TG_AGENT_FREE_NAVIGATION=1`). While it is on, the bot warns in its log and in Telegram
on every start.

Other useful settings in `secrets.env`:

```bash
export TG_AGENT_DEFAULT_AGENT="codex"     # claude | cursor | codex; empty = ask once
export TG_AGENT_MENU_COMMANDS="project,new,cancel,stop,whoami,help"   # menu order
export TG_AGENT_CLAUDE_PERMISSION_MODE="plan"   # read-only Claude; default acceptEdits
export TG_AGENT_SANDBOX="1"                     # Cursor/Codex in their own sandbox
```

## Security

The bot runs agents on your computer from a chat, so treat it as remote access to your
machine. The essentials (details in **[SECURITY.md](SECURITY.md)**):

- Whitelist only your own Telegram id; turn on Telegram two-step verification.
- Private chats only; never add the bot to a group.
- The project list is a boundary of the bot, **not an OS sandbox**: agents run with your
  OS user's rights. For sensitive work, run the bot as a dedicated user or in a VM.
- Keep `secrets.env` private (`chmod 600`, git-ignored).
- Tokens, API keys and passwords the agent prints are masked before they reach Telegram
  (`sk-a[hidden]`).

## Running it

`start.sh` is the single control file:

```bash
./start.sh              # use TG_AGENT_START_MODE, or ask
./start.sh terminal     # run in this terminal; closing the window stops the bot
./start.sh daemon       # install and start the macOS LaunchAgent; terminal can close
./start.sh stop         # stop and remove the LaunchAgent
./start.sh restart      # reinstall and restart the LaunchAgent
./start.sh status       # LaunchAgent status
```

Set `TG_AGENT_START_MODE="terminal"` or `"daemon"` in `secrets.env` to skip the question.
The LaunchAgent starts at login and starts the bot again after a crash or a requested
restart (a Pro update), but not after you quit it. `TG_AGENT_LAUNCHD_KEEPALIVE="1"`
restarts it after quits too, `"0"` never. With `"1"`, a stop for a reason below unloads the
LaunchAgent until the next login (or until `secrets.env` is fixed), since launchd would
otherwise start it again every 10 seconds.

On Linux, `daemon`, `stop`, `restart` and `status` drive the `systemd --user` service
`kickagents.service` that `install.sh` sets up (`stop` stops it until the next login).
Without a systemd user manager (containers, WSL) they run the bot in the background under
`bin/supervise.py` instead: it restarts the bot after a crash, keeps its logs in `logs/`,
and does not start again after a reboot.

**When the bot keeps exiting** (the same rules on macOS, Linux and Windows,
`agentbot/crashguard.py`):

- A wrong setting in `secrets.env` or a bot token Telegram rejects: no restart, it would fail
  the same way. You get one desktop notification (and a Telegram message when the token
  still works) saying what to fix; the bot starts again by itself when `secrets.env`
  changes.
- Another copy of the bot keeps all the messages for 3 minutes: this one stops and says so.
- Any other crash: it is started again after 10 s, then 20, 40... up to 5 minutes; 10
  minutes of normal running reset the count. After 8 crashes in a row it stays stopped,
  tells you once, and tries again at the next login, when you start it, or when you change
  `secrets.env` (on Linux with linger, "the next login" is the next reboot).
- Network problems and Telegram's rate limits never stop it: the bot waits them out.

`./start.sh status` (`start.ps1 status`) says why it is stopped, if it is.

On Windows, `start.ps1` is the control file. From any PowerShell window:

```powershell
$ka = "$env:LOCALAPPDATA\kickagents\start.ps1"   # or wherever you installed it
powershell -NoProfile -ExecutionPolicy Bypass -File $ka status   # running or not, logs folder
powershell -NoProfile -ExecutionPolicy Bypass -File $ka stop      # stop the bot and its agents
powershell -NoProfile -ExecutionPolicy Bypass -File $ka start     # start in the background
powershell -NoProfile -ExecutionPolicy Bypass -File $ka restart
```

Also `logs` (last lines), `terminal` (run in this window) and `uninstall` (stop and remove
the login task; files and settings stay). The scheduled task `kickagents` runs
`bin/supervise.py` at every login (and checks every 5 minutes): it restarts the bot after a
crash, keeps its logs in `logs\`, and after `stop` leaves it stopped until `start`.

**With pip (advanced).** `pip install .` from a checkout (or the release tarball) installs
the `agentbot` package and a `kickagents-bot` command that runs the bot in the foreground.
It keeps its settings in `~/.kickagents/secrets.env` (a variable already set in the
environment wins) and the Pro package in `~/.kickagents/pro`, never in site-packages. The
installer, the background service, the pairing code and the macOS app need the full
folder: use the steps above for those.

**macOS menu bar indicator.** When `swift` is available, `start.sh` also starts a small
status-bar icon that shows the bot is running (`Hide Icon`, `Quit kickagents`). It runs no
commands. Disable it with `TG_AGENT_MENU_BAR="0"`.

## How it works

```
start.sh        entry point             bin/bot.py     Python entry point
start.ps1       Windows entry point     bin/supervise.py  keeps it running (Windows, no systemd)
agentbot/       the bot (open core)     tests/         unit and end-to-end tests
templates/      secrets and launchd templates
```

One message starts the selected agent CLI headless in your project and streams its
stream-json output back to the chat as it happens. Everything agent-specific sits behind
one `Backend` class per agent. Pro plugs in through `agentbot/hooks.py`; the core never
checks a license itself.

Robust delivery: the worker never dies silently, sending retries on Telegram rate limits,
a watchdog keeps you posted during long silent steps, and if the bot restarts mid-request
it tells you so.

## Development

```bash
python3 -m unittest discover -s tests
```

The end-to-end tests stream fake agent output through the real runner and a fake Telegram
transport. No network or agent CLI is needed.

Environment variables use `TG_AGENT_*`; legacy `TGCLAUDE_*` names are still read.

## License

The core is **Fair Source** under the [Functional Source License, Version 1.1, MIT Future
License](LICENSE) (FSL-1.1-MIT). You can read, run, modify and share it, for yourself, at
work and in your company. The one thing it does not allow is selling it, or a product built
from it, as a competing commercial product or service. Two years after each release, that
release becomes MIT-licensed. Pro is a separate, closed package.

## Contacts

Questions, done-for-you setup, team licenses and security reports: see the project page.

kickagents is not affiliated with Anthropic, Cursor or OpenAI. Claude, Cursor and Codex are
trademarks of their owners.
