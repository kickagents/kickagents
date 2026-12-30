# Troubleshooting

Start with **`/diag`** in the chat: it reports versions, agent logins, folders and file
modes, and is safe to share. If the bot does not answer at all, look at the logs:

- macOS: `launchd.err` and `launchd.out` in the kickagents folder; `./start.sh status`.
- Linux: `journalctl --user -u kickagents -f`; `systemctl --user status kickagents`.
- Windows: `bot.err.log` and `bot.out.log` in the `logs` folder of the kickagents folder;
  `start.ps1 status` or `start.ps1 logs`.
- Who was served or denied: the audit log, `~/.telegram-agent-bot-audit.log` by default
  (`TG_AGENT_LOG`).

To see errors directly, stop the service and run the bot in a terminal:
`./start.sh terminal` (Windows: `start.ps1 stop`, then `start.ps1 terminal`).

On Windows, run `start.ps1` and `install.ps1` from any PowerShell window as
`powershell -NoProfile -ExecutionPolicy Bypass -File "<folder>\start.ps1" <command>`:
a plain `.\start.ps1` fails outside that folder or where scripts are disabled (the
default).

Never post your bot token or `secrets.env` when asking for help.

## Python version

**Symptom:** the installer says `python3 not found` or `Python 3.9+ is required`.

- macOS: `xcode-select --install` or `brew install python`, then open a new terminal.
- Linux: install `python3` with your package manager (e.g. `sudo apt install python3`).
- Check with `python3 -V`. The bot uses whatever `python3` is first on `PATH`, both in
  the installer and in `start.sh`.
- Windows: Python 3.9+ from `winget install Python.Python.3.13` or
  [python.org](https://www.python.org/downloads/windows/), then open a new PowerShell
  window. Typing `python` opens the Microsoft Store instead? That is a Windows stub, not
  Python; the installer skips it, so install a real Python (or turn the stub off in
  Settings, Apps, Advanced app settings, App execution aliases). The installer saves the
  Python it found to `.python-path`; run it again after installing another one.

## Bot token rejected

**Symptom:** `Telegram did not accept this token. Check it and try again.`

Telegram itself answered that the token is invalid (HTTP 401 or 404).

- Copy the whole token from @BotFather (`123456789:AA...`), with no spaces or line breaks.
- If you revoked or regenerated it in @BotFather, only the newest token works.

**Symptom:** `Could not reach Telegram (network problem: ...)`.

The token was not checked at all: this machine could not reach `api.telegram.org` (no
network, DNS, proxy, firewall, blocked in your region, or Telegram returned a server
error). Your token is kept: fix the connection and press Enter to retry with the same
token, or Ctrl+C to quit. Test with `curl -sS https://api.telegram.org` from the same
machine. Behind a proxy, export `HTTPS_PROXY` before running `./install.sh`.

**Windows: `CERTIFICATE_VERIFY_FAILED`.** Python uses the root certificates Windows already
has, and a fresh Windows downloads a missing root only for its own requests.
`install.ps1` makes Windows fetch `api.telegram.org` once first, so just run it again. If it
persists, open `https://api.telegram.org` once in Edge, or run
`Invoke-WebRequest -UseBasicParsing https://api.telegram.org`, then retry.

**Token stopped working later** (the log shows `getUpdates: HTTP Error 401: Unauthorized`):
run `./install.sh` again. It notices that the saved token does not work and asks for a new
one. To switch to a different bot on purpose, clear the old token first:
`python3 bin/setup_helper.py unset TG_BOT_TOKEN`, then `./install.sh`.

**`getUpdates: HTTP Error 409: Conflict` in the log:** two copies of the bot poll the
same token (for example `./start.sh terminal` while the LaunchAgent runs, or the same
token on two machines). Stop one of them.

## Pairing link does not work

The pairing code has no time limit, but it works **once**: it is deleted as soon as an
account pairs. What the bot replies tells you what is going on:

| Bot reply | Meaning | Fix |
|---|---|---|
| `Wrong pairing code.` | The running bot has a different code than the link (for example an old link, or the code changed after the bot started). | Run `./install.sh` again and use the link it prints now (it restarts a running bot, so the bot and the link use the same code). |
| `This bot has no owner yet. Your user id: ...` | No pairing code is configured. | Run `./install.sh` again, or put that id into `TG_ALLOWED_USER_IDS` in `secrets.env` and restart. |
| Nothing at all | The bot is not running, it already has an owner, or this account sent 5 wrong codes (it is then ignored until the bot restarts). | Check the logs above. The running bot also prints the current link as `[setup] Pair your Telegram account: ...`. |

**The wrong account paired** (or you changed phones and Telegram accounts): clear the
owner and pair again:

```bash
python3 bin/setup_helper.py unset TG_ALLOWED_USER_IDS
./install.sh
```

The installer restarts a running bot (launchd or systemd), so it forgets the old owner.
Group chats never work: the bot answers in private chats only.

## Agent CLI not logged in or not found

**Symptom:** `/diag` shows `NOT logged in`, or the agent fails with an authentication
error.

Log in **on the computer that runs the bot**, as the same OS user:

- Claude Code: `claude auth login` (check: `claude auth status`)
- Cursor: `cursor-agent login` (check: `cursor-agent status`)
- Codex: `codex login` (check: `codex login status`); for an API key,
  `codex login --with-api-key`

Long-lived keys avoid expiring logins: `CURSOR_API_KEY` in `secrets.env` for Cursor,
an OpenAI API key via `codex login --with-api-key` for Codex. Pro can also run the login
from the phone (`/login`).

**Symptom:** `CLI not found (...)`, although the command works in your terminal.

The background service may have a shorter `PATH` than your shell. Put the full path into
`secrets.env` and restart the bot:

```bash
command -v claude cursor-agent codex     # find the full paths
export TG_AGENT_CLAUDE_BIN="/full/path/to/claude"     # in secrets.env
export TG_AGENT_CURSOR_BIN="/full/path/to/cursor-agent"
export TG_AGENT_CODEX_BIN="/full/path/to/codex"
```

On macOS the LaunchAgent gets the `PATH` of the shell that installed it (or
`TG_AGENT_LAUNCHD_PATH` if set); re-run `./install.sh` or `./start.sh restart` after
changing it. A self-updating CLI can briefly vanish during an update; the bot retries once,
so resending the message usually works.

## The background service does not start

### macOS (LaunchAgent)

- `./start.sh status` shows whether the LaunchAgent is loaded; read `launchd.err` in the
  kickagents folder for the reason.
- `./start.sh restart` reinstalls and restarts it.
- `Quit kickagents` in the menu bar stops the bot until the next login. After a crash
  launchd starts it again by itself (10 seconds later). Set
  `TG_AGENT_LAUNCHD_KEEPALIVE="1"` in `secrets.env` and run `./start.sh restart` to
  restart it after quits too, `"0"` to never restart it. With `"1"`, a wrong setting, a
  rejected token or 8 crashes in a row unload the LaunchAgent until the next login (or
  until `secrets.env` is fixed); `./start.sh status` says why.
- Moved or renamed the kickagents folder? The LaunchAgent still points to the old path.
  Run `./install.sh` again from the new folder.
- A project in Desktop, Documents or Downloads may be blocked for background processes
  by macOS privacy settings. Allow access in System Settings, Privacy & Security, or keep
  projects elsewhere. The setup wizard does not search these folders on macOS (the first
  look would wait for a dialog on the Mac's screen); send the project's full path in the
  folders step to add it, and answer the dialog on the Mac if one appears. Denied it
  earlier? Allow the bot in System Settings, Privacy & Security, Files and Folders, then
  send the path again.

### Linux (systemd user service)

- `systemctl --user status kickagents` and `journalctl --user -u kickagents -n 50` show
  the reason.
- `systemctl --user restart kickagents` after changing `secrets.env` by hand. Running
  `./install.sh` again (for example after an update) restarts an active service itself.
- `Failed to connect to bus`: run `systemctl --user` in a real login session of that user
  (for example SSH in as that user), not through `su` or `sudo`.
- The bot stops when you log out (a headless server, SSH only): run
  `sudo loginctl enable-linger $USER` once, so the user service keeps running.
- No systemd at all (containers, WSL): `./start.sh daemon` runs the bot in the
  background (logs in `logs/bot.err.log`, `./start.sh status` and `./start.sh stop` work
  too, no start after a reboot), or run `./start.sh terminal` inside `tmux` or `screen`.

### Windows (scheduled task)

- `start.ps1 status` shows whether it runs; `start.ps1 logs` (or `logs\bot.err.log`)
  shows why not. The scheduled task `kickagents` (Task Scheduler, no admin rights) starts
  the supervisor at every login and every 5 minutes; it restarts the bot after a crash.
- `start.ps1 stop` keeps it stopped (also after a login) until `start.ps1 start`.
- `Please run this in a normal (not Administrator) PowerShell window`: the bot and its
  files must belong to your own account. Open PowerShell without "Run as administrator".
- Started over SSH without a desktop login, the bot stops when the SSH session closes.
  Log in to the desktop once, or run `start.ps1 start` after logging in.
- Moved the kickagents folder? Run `install.ps1` again from the new folder.
- Installed outside your user folder (for example `C:\kickagents`): other users of the
  computer could read `secrets.env`. The installer warns, and the bot gives `secrets.env`
  and its state files an owner-only ACL (you and SYSTEM). Better: keep it under your user
  folder (the default `%LOCALAPPDATA%\kickagents`).
- `This message is too long for Windows`: the Windows command line holds 32767
  characters. Long messages go to Claude, Codex and Cursor (with live approvals) on stdin;
  otherwise save the text to a file in the project and ask the agent to read it.

### All systems

- `[fatal] TG_BOT_TOKEN is not set`: `secrets.env` has no token; run `./install.sh`.
- `[fatal] TG_AGENT_PROJECTS path is not a directory: ...`: a project folder was moved or
  deleted. Fix it with `/setup`, or edit `TG_AGENT_PROJECTS` in `secrets.env` and restart.
- `[fatal] ... contains unknown command` or `must be one of`: a typo in
  `TG_AGENT_MENU_COMMANDS` or `TG_AGENT_DEFAULT_AGENT` in `secrets.env`.

## Still stuck

Open a bug report with your `/diag` output, OS, Python version and agent CLI versions.
Remove tokens and private paths first. Security problems go privately through
[SECURITY.md](../SECURITY.md).
