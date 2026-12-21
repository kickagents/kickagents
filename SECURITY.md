# Security and threat model

kickagents lets you drive a coding agent on your own computer from Telegram. Put
plainly, that is **remote code execution on your machine, triggered from a chat**.
This document says what protects you, what does not, and what you should do about it.

## What the bot is and is not

- It runs **on your machine**, as your OS user, and talks to Telegram by **long polling**:
  outbound HTTPS only, **no open port, no tunnel, no web server**.
- There is **no kickagents server** in the path of your prompts, code or answers. Your
  messages go Telegram -> your bot -> the agent CLI on your machine, and back.
  The only call to a kickagents server is Pro's license renewal: once a day it sends the
  license key (your Telegram id, license id, plan, expiry) to
  `https://license.kickagents.com/v1/renew` and nothing else. Set
  `KICKAGENTS_LICENSE_SERVER=` (empty) to turn it off and renew with `/license <key>` by hand.
  The first `/license <key>` also downloads the Pro package from the same server over
  HTTPS. The server is not trusted with that code: every Pro build has a manifest (file,
  SHA-256, size, version, platform) signed offline with a release key whose public half is
  pinned in the core (`agentbot/release_keys.py`). The core installs a build only if the
  signature is valid and the archive matches it, never an older version than the one
  installed, and only from an `https` server. A compromised license server cannot push code.
  Only one compiled module file is extracted into `pro/`, which is searched after the
  standard library.
- It runs the **official, unmodified** agent CLIs (`claude`, `cursor-agent`, `codex`)
  with **your own** logins. The bot never asks for, stores or forwards your agent
  passwords or tokens. Login from the phone (Pro) only forwards the approval link and
  code that the official CLI prints. Plan limits (Pro) are read from what the CLIs
  themselves print; only if Cursor's `/usage` screen cannot be read does Pro ask Cursor's
  own server with the locally stored Cursor login, for that one request, without keeping
  or logging it.
- It is **Python standard library only**: no third-party packages, so no dependency
  supply chain to trust.

## Who can talk to the bot

| Control | How it works |
|---|---|
| User whitelist | Only Telegram user ids in `TG_ALLOWED_USER_IDS` are served. Everyone else is ignored and logged as `denied`. With an empty whitelist the bot only replies with the sender's id so you can fill it in; it runs nothing. |
| Pairing | The installer writes a random one-time code (16 characters) and prints a `t.me/<bot>?start=<code>` link in your terminal. While the whitelist is empty, only a message with that code makes its sender the owner; the code is then deleted. Wrong codes are logged and a sender is ignored after 5 of them. Without a code nobody can pair. |
| Private chats only | Messages from groups and channels are dropped, so output never leaks to other members. |
| Your Telegram account | Whoever controls your Telegram account controls the bot. Turn on Telegram two-step verification and review active sessions. |
| Bot token | Stored in `secrets.env` (`chmod 600`; on Windows private to your user, git-ignored). A leaked token lets someone read the messages sent to the bot and send messages as it, but **not** run commands: commands are accepted only from whitelisted user ids. If it leaks, revoke it in @BotFather (`/revoke`). |

## What the agent can reach

| Control | How it works |
|---|---|
| Project allowlist (default) | The bot only works inside folders listed in `TG_AGENT_PROJECTS`. Without a list it runs no agent (setup mode) until you pick folders. Navigation, file previews and files the agent asks to send are checked against this list. New files the agent creates are sent to the chat wherever its tools report them, also outside the list (turn sending off with `TG_AGENT_SEND_FILES=0`). |
| Free navigation (opt-in, Pro) | `TG_AGENT_FREE_NAVIGATION=1` opens the whole disk. The bot warns in its log and in Telegram on every start while it is on. |
| File sending | Files the agent asks to send (`[[send: path]]`) must be inside the allowlist. |
| Uploads | Files you send to the bot are saved under `~/.telegram-agent-bot-files` and never sent back as "new files". |

**Important: the project allowlist is a boundary of the bot, not an OS sandbox.** Once
an agent runs, it acts with your OS user's rights, and the CLIs are started in their
non-interactive modes:

| Agent | Mode the bot uses | What it means |
|---|---|---|
| Claude Code | `--permission-mode` from `TG_AGENT_CLAUDE_PERMISSION_MODE` (default `acceptEdits`), optional `--allowedTools` / `--disallowedTools` | Edits files without asking. Set `plan` for read-only analysis, or restrict tools. |
| Cursor | `--force` (with `TG_AGENT_SANDBOX=1`: plus `--sandbox enabled`) | Runs commands without asking; with the setting, inside Cursor's sandbox. |
| Codex | `--dangerously-bypass-approvals-and-sandbox` (with `TG_AGENT_SANDBOX=1`: `sandbox_mode="workspace-write"`, `approval_policy="never"`) | Runs commands without asking; with the setting, it can write only inside the project and has no network. |

A headless agent cannot stop and ask you, so these modes are what makes it usable from a
phone. The price: by default an agent can read or change anything your OS user can,
including outside the project. **`TG_AGENT_SANDBOX=1`** turns on the agents' own sandboxes
for Cursor and Codex (for Claude use `plan` mode or `--disallowedTools`). Expect some tasks
that need the network or files outside the project to fail; that is the point.

## Threats and what to do

| Threat | Risk | Mitigation |
|---|---|---|
| Someone else gets into the chat | Full control of the agent | Whitelist only your id; Telegram two-step verification; never add the bot to groups. |
| Bot token leaks | Your prompts and answers can be read; no command execution | Keep `secrets.env` private; revoke the token in @BotFather. |
| **Prompt injection**: a file, web page, issue or dependency in the project tells the agent to run something harmful | The agent may follow it, with your user's rights | Run the bot as a **dedicated OS user, a VM or a container** that holds only the projects it needs; use Claude `plan` mode or `--disallowedTools` for untrusted code; review what the agent did (the live stream shows every command). |
| Secrets on the machine (SSH keys, cloud credentials, `.env` files) | An agent or an injected prompt can read them and print them into the chat | The bot **masks secrets in everything it sends** (see below). Still: a dedicated user or VM without your personal secrets. |
| Telegram is not end-to-end encrypted for bots | Telegram's servers can see prompts and answers | Do not paste secrets into the chat; for regulated code, wait for the Slack / Teams / Matrix adapters or keep the bot to non-sensitive projects. |
| A runaway command | Long or destructive runs | `/cancel` kills the whole process group; `TG_AGENT_TIMEOUT_SEC` sets a hard limit; a watchdog reports long silent steps. |
| Free navigation left on | The whole disk is reachable from the chat | Off by default, Pro only, warns on every start. |
| "Always allow" on a command that runs other commands | A rule for `bash`, `python3`, `sudo` or `git -c alias.x='!cmd'` would allow anything | Not offered for the shells, interpreters and wrappers on the bot's list (`agentbot/approvals.py` `_WRAPPERS`: `bash -c`, `python3`, `node -e`, `env`, `eval`, `xargs`, `sudo`, `arch`, `chroot`, ...), `find -exec`/`-delete`, a program given by a path or a script file, the `run`/`exec`/`dlx`/`x` subcommands of `npm`, `pnpm`, `yarn`, `uv`, `poetry`, `go`, `cargo`, `docker`, `kubectl` and similar, and `git -c`/`--config-env`/`--exec-path`: these are asked every time, with Allow and Deny only. A git rule names its subcommand (`Bash: git status`). The list is not exhaustive: a program that is not on it but runs commands it is given (or a build target the agent can edit) still gets "Always", so use it for programs you trust. Rules are per chat and project and last until the bot restarts. |
| Another local process talks to the approvals socket | It could try to answer a pending request | The socket is in a private (0700) temp folder and every request needs the random key of a live run. A client that connects and sends nothing is dropped after 30 s, a message that is not a JSON object is refused, and at most 32 requests are open at once. On Windows the channel is loopback TCP, so the key is the only guard; it is passed to Claude in its `--mcp-config` argument, which other processes of the same machine can read. |

## Secret masking

Before any text leaves for Telegram, the bot replaces things that look like credentials
with a short prefix and `[hidden]`: Anthropic, OpenAI, GitHub, GitLab, AWS, Slack, Google
and Telegram tokens, JWTs, `Bearer` headers, private key blocks, passwords in URLs
(`postgres://user:[hidden]@host`) and `NAME=value` pairs whose name says secret, token,
password or key. It is on by default (`TG_AGENT_REDACT_SECRETS=0` turns it off).

It is a safety net, not a guarantee: a secret in an unknown format can still get
through, and **files the agent sends are not changed**.

## Credential handling

- **Agent logins stay with the agent CLIs.** The bot runs the official, unmodified
  `claude`, `cursor-agent` and `codex` binaries, and each keeps its own login where it
  always does. The bot does not read, copy or store Claude credentials. (The one place
  that reads a stored agent login is the Cursor usage fallback described above.)
- **Login from the phone (Pro `/login`).** The bot starts the CLI's own login command
  (for Claude Code: `claude auth login`) as a child process and forwards the approval link
  it prints. You sign in on the provider's own page in your browser; your password and
  session never pass through the bot.
- **The pasted code.** If the sign-in page shows a code, you send it to the bot. While that
  login runs, the next plain message is written only to the stdin of that CLI process. It
  is not passed to the agent, not written to `audit.log`, the state file or the service
  logs, not echoed back in the chat and not sent to any kickagents server. The bot then
  deletes your message with the code (Telegram allows this for 48 hours; if deleting fails,
  the bot tells you so you can delete it yourself). A message that arrives after the login
  process has ended is dropped too, so a late code never reaches the agent.
- **What remains.** Bot chats are not end-to-end encrypted, so the code passes through
  Telegram's servers like any other message. It is a one-time code for that login only.
  For no chat round trip at all, log in on the computer, or use a long-lived key in
  `secrets.env` where the agent supports one (`CURSOR_API_KEY`, `OPENAI_API_KEY` for Codex).

## Logs and data

- `audit.log` (mode `0600`) records who sent what, when and with which agent (prompt
  truncated to 200 characters), plus denied users. Secrets in its text values are masked
  the same way as outgoing messages, before the prompt is cut.
- Chat state (current folder, session id, settings) is kept next to the audit log
  (`<audit log>.state.json`), with the first 200 characters (masked) of a running
  prompt so a restart can name it.
- Nothing is sent anywhere except to Telegram and to the agent CLIs you run.
- Pro: the license key is checked **offline** (a signature bound to your Telegram user id).
  Key renewal and updates contact the license server with your Telegram user id and
  license id only, never prompts, code or files.

## Recommended setup for teams and sensitive code

1. A dedicated OS user or VM per bot, with only the repositories it needs and no personal
   credentials.
2. `TG_ALLOWED_USER_IDS` with named people only; Telegram two-step verification for each.
3. Claude `plan` mode or `--disallowedTools` where edits are not wanted.
4. Keep free navigation off.
5. Ship `audit.log` to your log system if you need an audit trail.

## Reporting a vulnerability

Please report security issues privately, not in public issues: use GitHub's private
vulnerability reporting (the repository's **Security** tab, **Report a vulnerability**).
Include steps to reproduce; you will get an answer within a few days.
