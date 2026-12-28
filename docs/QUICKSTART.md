# Quickstart

From zero to your first task in about five minutes. For the full reference see the
[README](../README.md); if something fails, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## 1. Check the machine

- macOS or Linux with Python 3.9 or newer: `python3 -V`.
- Or Windows 10/11 with Python 3.9 or newer: `py -3 -V`. Missing? `winget install
  Python.Python.3.13`, then open a new PowerShell window. Use a normal (not
  Administrator) PowerShell.
- At least one agent CLI installed **and logged in on this computer**:

  | Agent | On PATH as | Log in with |
  |---|---|---|
  | Claude Code | `claude` | run `claude` once, or `claude auth login` |
  | Cursor | `cursor-agent` | `cursor-agent login` |
  | Codex | `codex` | `codex login` |

  Check the login with `claude auth status`, `cursor-agent status` or `codex login status`
  (the same commands `/diag` uses later).

## 2. Get the code

Pick one. All three end in the same installer (step 4).

```bash
curl -fsSL https://kickagents.com/install | bash         # downloads, checks SHA256, runs step 4
brew install kickagents/tap/kickagents && kickagents setup   # Homebrew, then step 4
git clone https://github.com/kickagents/kickagents.git && cd kickagents   # then ./install.sh
```

On Windows, in PowerShell:

```powershell
irm https://kickagents.com/install.ps1 | iex     # downloads, checks SHA256, runs step 4
```

It puts the bot in `%LOCALAPPDATA%\kickagents`. From a download or clone, run step 4
yourself.

The first two macOS/Linux ways put the bot in `~/kickagents`. With Homebrew, run
`kickagents setup` again after `brew upgrade kickagents`; your settings stay. `kickagents start`, `stop`, `restart`
and `status` control the background service.

## 3. Create your bot

In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, pick a name and
a username ending in `bot`, and copy the token (looks like `123456789:AA...`). Keep it
private: it controls the bot.

## 4. Run the installer

```bash
./install.sh
```

It will:

1. check Python and the agent CLIs,
2. ask for the token (input is hidden) and verify it with Telegram,
3. save everything to `secrets.env` (`chmod 600`, git-ignored),
4. give the bot the kickagents name, avatar, texts and command menu (skip with
   `./install.sh --no-brand`),
5. create a one-time pairing code,
6. start the bot in the background: a LaunchAgent on macOS, a `systemd --user` service on
   Linux.

Use `./install.sh --no-start` to configure without starting. The installer is safe to run
again.

On Windows the installer is `install.ps1`, with the same steps; it starts the bot through
the scheduled task `kickagents` (at every login, no admin rights):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1    # -NoStart, -NoBrand
```

## 5. Pair your phone

The installer prints a link like `https://t.me/<your_bot>?start=<code>`. Open it on your
phone and press **Start**. The first account that sends the code becomes the bot's only
owner; the code is then deleted.

## 6. Finish setup in Telegram

The bot asks you to pick an agent and the project folders (found git repositories are
suggested, or send any path). The free edition allows up to 2 projects. Until
folders are picked, no agent runs.

## 7. Send a task

Pick a project with `/project` and write what you want, for example "run the tests and fix
what fails". Progress streams into the chat; files the agent creates are sent back.

Useful next:

- `/cancel` stops the running request, `/new` starts a fresh conversation.
- `/setup` changes the agent or folders later.
- `/diag` prints a setup report that is safe to share.
- Read [SECURITY.md](../SECURITY.md): the bot is remote code execution on your machine
  from a chat, so whitelist only yourself and turn on Telegram two-step verification.

## Stop or remove

- macOS: `./start.sh stop` stops and removes the LaunchAgent; `./start.sh daemon` starts
  it again.
- Linux: `./start.sh stop` stops the service until the next login, `./start.sh daemon`
  starts it again. To stop it for good:
  `systemctl --user disable --now kickagents kickagents-config.path`;
  `systemctl --user enable --now kickagents kickagents-config.path` starts it again.
- Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File "<folder>\start.ps1" stop`
  stops the bot (agents that are still working keep running and may finish); it stays
  stopped, also after a login, until `start`.
  `status`, `restart` and `logs` work the same way; `uninstall` also removes the login
  task. The installer prints the exact command with your folder.
