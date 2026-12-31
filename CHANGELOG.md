# Changelog

All notable changes to the open core are listed here. Versions follow
[Semantic Versioning](https://semver.org/); the format follows
[Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

- Add-ons can follow a run as structured events: `Sink.observe(fn)` gets `start`, `line`,
  `tool` (name and raw arguments), `tool_result` (a failed tool) and `end` for every turn of
  every agent. Nothing listens in the free edition; a failing observer is logged and skipped.
- `secrets.env` writes in one process take turns, so two settings saved at the same moment
  (the setup wizard and an add-on) both survive.
- Approvals can be answered from another channel than the card's buttons:
  `ApprovalBroker.listeners` see each request and its outcome, `decide()` answers it (the
  first answer wins, the card then says where and when it was answered) and `extra_rows`
  adds buttons under the card. `pro_api` exports `approvals`.
- macOS: the setup wizard no longer stops at "2/4 · Which folders". Its search for git
  projects looked into Desktop, Documents and Downloads, and macOS holds a background
  process's first look there until somebody answers a dialog on the Mac's screen. Those
  folders are no longer searched on macOS (Pictures, Movies, Music and Library with
  iCloud Drive never were); send a path there to add a project. The search starts in the
  background when the wizard opens, so the list is usually ready when the agent is
  picked.
- On every system the wizard's search for git projects now gets 3 seconds and shows what
  it found by then (before: up to 4000 folders, no time limit), so a very large or
  network home folder may list fewer projects; send a path to add any other one.
- A typed project path that does not answer in 5 seconds gets a reply instead of a hang:
  on macOS about the privacy dialog, everywhere about a slow or sleeping network drive
  (send the path again in a moment; the first check keeps running). A folder macOS
  denied access to is no longer called "Not a folder": the reply says where to allow it.
- A model picked with `/model` right after the first `/license` is used at once. Turning
  Pro on (or off) at runtime did not update the chats, so agents ignored the choice until
  the bot restarted.
- The bot no longer restarts forever when restarting cannot help. A wrong setting
  (exit 78) or a token Telegram rejects (401, exit 77) stops it with one notification
  saying what to fix, and it starts again by itself when `secrets.env` changes
  (`kickagents-config.path` on Linux, a small watcher LaunchAgent on macOS, the login task
  on Windows). Another copy that keeps every update for 3 minutes stops this one (exit 76).
  Other crashes restart after 10 s doubling up to 5 minutes, reset after 10 minutes of
  normal running; after 8 crashes in a row it stays stopped until the next login or a
  start (or a change to `secrets.env`). Run `./install.sh` again on Linux (the unit) and
  on macOS (the secrets.env watcher). If the bot cannot even load its own code (a broken
  update), a small fallback still ends the loop after 8 starts in 30 minutes.
- Windows: a fresh install no longer exits before pairing. secrets.env values followed by
  a comment (`export TG_AGENT_DEFAULT_AGENT=""  # ...`) kept their quotes, because
  `bin/supervise.py` reads the file without a shell; `$HOME` in its paths now becomes the
  home folder, as bash does, so the audit log and the chat state are saved again.
- Windows: the bot ends with its supervisor (a job with kill-on-close), so a killed
  supervisor no longer leaves a second bot on the same token; running agents are not part
  of that job and keep running. `start.ps1 stop` no longer prints "process not found".
- Windows: Cursor is found at `%LOCALAPPDATA%\cursor-agent` even when secrets.env still has
  the old macOS/Linux path from the template.
- macOS: a new install brings a crashed bot back (launchd KeepAlive after a crash, not
  after Quit). The template used to turn that off. Existing installs: remove
  `TG_AGENT_LAUNCHD_KEEPALIVE="0"` from secrets.env and run `./start.sh restart`.
- Linux: the systemd unit runs `./start.sh service`, so the bot is the service's main
  process. With `terminal`, a killed `start.sh` left its bot running unsupervised while
  systemd started a second bot on the same token. Run `./install.sh` again to update the
  unit.
- A prompt is never run twice after a crash: the bot notes the last update it handled, so
  the update Telegram hands out again after a restart (its offset was never confirmed) is
  skipped.
- Long answers are split by UTF-16 units, as Telegram counts its 4096 limit: a long line
  of emoji was refused twice (HTML, then plain text) and the answer was lost.
- Inline code next to bold (`` `a**b` **c** ``) no longer produces crossed tags that
  Telegram refuses (the message then went out as plain text).
- A 429 on a card edit keeps Telegram's real `retry_after` (it became 5 s), and the
  closing edit of a run waits for it, so a finished card no longer keeps its Stop button.
- Cards whose closing edit failed while the connection was down are closed when the run
  ends, so no dead Stop button is left behind.
- Ready for Cursor's `--stream-partial-output` (the bot does not pass it yet): the full
  text that follows the deltas would not be shown and stored twice.

- Approvals: a bot that closes the approval socket before reading the request (a broken pipe)
  is reported as "no answer", like a reset, never as the owner's denial.
- A message sent right after Stop no longer gets "A request is already running": the bot
  waits up to 3 seconds for the stopped request to release the chat.
- Claude's default formatting note (appended to its system prompt) is now neutral: bold
  headers, fenced code with a language tag, short lines and paragraphs. The code-review
  persona it carried (severity emoji legend, a Java example) is gone.
  `TG_AGENT_CLAUDE_TG_STYLE` still replaces it, and an empty value still turns it off.
- A prompt that starts with `-` (`-v`, `--help`, `- fix the list`) is sent to every agent
  as text: `claude -p`, `cursor-agent -p` and `codex exec` get it last, after `--`, and the
  Codex and Cursor bridges get it as one `--prompt=...` argument, so it can no longer be
  read as a command-line option.
- One stream event an agent CLI sends in an unexpected shape no longer ends the turn as
  "Request interrupted": the event is skipped (the first one of a run is logged
  with its traceback, the rest only counted) and the
  runner keeps reading, so the answer that follows still arrives.
- Approvals: a rule names the program inside a subshell group (`(cat x)` gives `Bash: cat`), and git rules name the subcommand even after global options (`git -C ~/p status`
  and `git -c core.pager=cat status` give `Bash: git status`; they used to give `Bash: git`,
  which allowed every git command).
- Approvals socket: a client that connects and sends nothing is dropped after 30 seconds,
  a request that is not a JSON object is refused instead of ending its thread with a
  traceback, and at most 32 requests are open at once (one more is refused with "too
  many open approval requests"). The approval helpers no longer report a connection that
  closed without a decision as "The owner denied this".
- The transport interface is written down (`telegram.Transport`), and the test doubles
  implement all of it (`tests/fakes.py`). The core no longer catches `TypeError` to retry
  a send with fewer arguments, which could send a message twice when a real error inside
  a send was a `TypeError`.
- The audit log and the restart journal in the state file mask secrets in prompts and
  errors (the same masking as outgoing messages, applied before the 200-character cut),
  so a token pasted into a prompt is not kept on disk in clear.
- A chat state or audit log that cannot be written (a full disk, a read-only home) is
  now reported in the bot's log, once an hour, instead of failing silently; a half-written
  state file no longer stays behind as `.tmp`.
- A numeric setting that is not a number (`TG_AGENT_TIMEOUT_SEC`, `TG_AGENT_MAX_PROMPT_LEN`,
  `TG_AGENT_STREAM_FLUSH_SEC`, `TG_AGENT_APPROVAL_TIMEOUT_SEC`) stops the bot with a clear
  `[fatal] NAME must be a number` line instead of a Python traceback; an empty value means
  the default.
- Pro download: the build path in the license server's answer must be an absolute path on
  the same server; anything that would send the license key to another host
  (`@other.host/...`, `//other.host/...`, a full URL) is refused. The code was already
  protected by the signed manifest; this protects the key.
- Attachments are downloaded straight to disk instead of through memory, and a download
  cut off midway leaves no half file. Sent documents use a random multipart boundary.
- `python3 -m agentbot` no longer imports a `kickagents_pro.py` that happens to sit in the
  directory it was started from (outside the install folder): Pro is loaded only from its
  own folder or the installed package.
- Diagnostics use Python's `logging` (`logging.getLogger(__name__)` in every module, set
  up once in `app.main()`). The output keeps its shape for launchd, systemd and
  `bin/supervise.py` logs: `[info] ...` on stdout, `[warn] ...` / `[error] ...` on stderr.
  A failing update or request is now logged with its traceback (`logger.exception`), and
  every log line is masked like outgoing messages. Secret masking also catches a bot token
  inside a Bot API URL (`/bot<token>/`). The unit tests no longer print bot warnings.
- Public-repo hygiene: no links to private folders or repositories, no personal names in
  test data, English only; a test (`tests/test_public_hygiene.py`) keeps it that way.
- `pip install` now gives a working bot. The helper programs the bot starts (the approvals
  MCP server and the Cursor and Codex bridges) moved from `bin/` into the package
  (`agentbot/helpers/`), so an installed copy finds them. A `pip install` adds the
  `kickagents-bot` command and keeps settings in `~/.kickagents` (`secrets.env`, `pro/`)
  instead of site-packages; a checkout or release tarball keeps them next to the code, as
  before. `pyproject.toml` uses the PEP 639 license fields (`license = "FSL-1.1-MIT"`,
  `license-files`), lists classifiers and project links, and holds the coverage settings
  (`.coveragerc` is gone). CI builds the wheel and starts it. `kickagents setup` removes
  the old copies of the moved helpers from `bin/` when it updates an install.
- Development: ruff and mypy settings in `pyproject.toml` and a `lint` CI job (pinned dev
  tools; the bot still needs nothing but the standard library). Unused imports and other
  findings are fixed, the public seams (`pro_api`, `hooks`, `backends/base`, `telegram`,
  `config`) carry type hints, `agentbot/py.typed` marks the package as typed, and
  `pro_api` lists its names in `__all__`. CI runs with a read-only token by default and
  cancels runs a newer push replaced.

## [0.2.0] - 2026-12-20

- The minimum Python is now 3.9 (it was 3.8): the installers, the diag output and
  `pyproject.toml` check for 3.9+, and CI tests 3.9 as the oldest version on Linux, macOS
  and Windows. The Pro add-on is built only for 3.9+. macOS's own python3 (Command Line
  Tools) is 3.9, so nothing changes there.
- Secret files now ask before going out in full. A secret-looking file the agent creates
  or names in `[[send: path]]` (until now sent as is) is sent masked, or as a
  "🔒 not sent" note for keys and certificates, followed by a warning that Telegram chats
  are not end-to-end encrypted and are stored on Telegram's servers, with two buttons:
  "⚠️ Send unmasked" sends the real file, read from disk at that moment (a file that
  changed since is sent and flagged, a removed one is not), at the user's own risk;
  "Keep masked" removes the buttons. The buttons expire after 1 hour and after a restart,
  work once, and only for the owner in that chat. `TG_AGENT_REDACT_SECRETS=0` sends every
  file as is without asking, as before.

- A new secret-looking file the agent creates (`.env`, `.env.*`, `secrets.env`,
  `credentials.json`, `.npmrc`, `.netrc`, `*.pem`, `*.key`, `id_rsa`, `*.p12`/`*.pfx`, ...)
  is no longer attached as is. Text files go out under the same name with every value
  replaced by `***` (keys, comments and empty values kept, known token formats masked);
  private keys, certificates, keystores and binary files are not sent, only a
  "🔒 <name> created (secret file, not sent)" note. The masked copy lives in a temp folder,
  never in the project. Follows `TG_AGENT_REDACT_SECRETS`.

- A bot restart (crash, `./start.sh restart`, a Pro update) while an agent was working now
  sends one notice per run naming the agent and the project folder: the agent was left
  running and may still finish, but its answer will not come to the chat; send the task
  again (or /resume in Pro). If the agent is already gone the notice says so. The old
  progress card loses its dead Stop button. Nothing is killed; runs older than 24 hours
  and a damaged state file are skipped silently.
- Agents that are still working keep running when the bot stops or restarts, on every
  OS, as on macOS: Windows (their Job Object no longer has "kill on job close", and
  `start.ps1 stop`/`restart` end only the verified supervisor and bot instead of the whole
  process tree) and Linux (the systemd unit sets `KillMode=process`; run the installer
  again to update an existing unit). Stop in Telegram still ends the agent and
  everything it started.
- The approvals broker no longer leaves a `kickagents-...` folder in the temp directory
  per run: its folder (now `kickagents-approvals-<pid>-...`) is removed when the bot exits,
  and folders left by a bot that was killed are removed at the next start (only this
  user's, only when that bot process is gone and nothing but the socket is inside).
- "➕ Add or remove projects" opens the project picker directly (current projects ticked)
  instead of the whole setup: Save changes only the projects and keeps the agent,
  permissions and folders setting. Before an agent is chosen it is still the full setup;
  "🔁 Run setup again" and `/setup` are unchanged, and none of them opens while a task runs.
- `/license <key>` in the free edition downloads Pro in the background: Stop, Allow/Deny
  and new messages keep working during the download (up to 200 MB), a second `/license`
  meanwhile is told one is running, and every failure (disk full, damaged archive, an
  error while turning Pro on) gets an answer instead of silence.
- The LaunchAgent and the systemd unit set `KICKAGENTS_SUPERVISOR` (`restart`, or `once`
  with `TG_AGENT_LAUNCHD_KEEPALIVE=0`), like `bin/supervise.py`: Pro offers "Restart now"
  only when exit 75 really brings the bot back, not under `./start.sh terminal`.
- Attachments: a file over 20 MB gets a clear answer (Telegram lets bots download files
  only up to 20 MB; put it in the project folder and name its path) instead of "Couldn't
  download the attachment". On Windows a file name with `? | : * < > "` or a device name
  (CON, NUL) is saved under a safe name instead of failing.
- Windows: the installer and start.ps1 print commands that work from any new PowerShell
  window (`powershell -NoProfile -ExecutionPolicy Bypass -File "<folder>\start.ps1" stop`);
  `.\start.ps1 stop` failed there (wrong folder, scripts disabled by default).
- Windows: the installer finds Cursor where the bot runs it from
  (`%LOCALAPPDATA%\cursor-agent\cursor-agent.cmd`), so a Cursor installed in an earlier
  window (PATH not refreshed yet) no longer ends the install with "No agent CLI found".
- Linux and Windows (Python before 3.12): a file the agent edited deeper than four folders
  or inside a dot folder (`.github/workflows/ci.yml`) is no longer attached as a "new file"
  after every turn. Without a file birth time, a tool-reported path counts as new only if
  it did not exist when the tool call was seen (Codex: its change kind). macOS unchanged.
- An agent CLI that cannot start (not found, not executable, a Windows batch file) ends
  the progress card with the error instead of leaving it at "starting..." with a Stop
  button; any start error (not only "not found") names the TG_AGENT_*_BIN setting.
- Setup again (/setup, "Add or remove projects") lists the current projects first and
  ticked, so adding a project no longer drops the others; untick one to remove it. It no
  longer stops a running task: it says a task is running and offers a Stop button.
- Codex: an error that merely contains "401" or "login" inside an id or path (a thread
  id like codex-sess-14012) is no longer reported as "Not logged in to Codex".
- An old button no longer acts on a newer request: Allow/Deny on an approval card, Stop on a
  progress card and "Allow and continue" carry a random id instead of a counter that
  restarted with the bot or stayed the same from one run to the next. A stale tap is
  answered "already answered", "already ended" or "expired" and changes nothing.
- Windows hardening: `start.ps1 stop` ends the bot only when the saved pid is still its
  supervisor (Windows reuses pids) and the bot stays stopped until `start.ps1 start` (the
  login task no longer brings it back within 5 minutes); `start` runs through the login
  task when there is one, so the bot outlives the window or SSH session that started it.
  A message too long for the Windows command line (32767 characters) goes to the agent on
  stdin (Claude, Codex, Cursor with live approvals) or gets a clear "too long for Windows"
  message instead of "CLI not found". Installed outside the user's folder, secrets.env and
  the bot's state get an owner-only ACL and the installer warns about the folder.
- Linux: `./start.sh daemon | stop | restart | status` work (they were macOS only): with
  the systemd user service they call `systemctl --user`, without systemd (containers,
  WSL) they run the bot in the background under `bin/supervise.py`. The systemd unit now
  works from a folder whose path holds spaces, `%`, `$` or quotes, and `install.sh` no
  longer fails where `systemctl` exists but no user manager runs. macOS is unchanged.
- Fixes from the live Windows E2E: the installer works on a fresh Windows (Python could not
  verify Telegram's certificate until Windows downloaded its root); Cursor is found where
  its installer puts it and starts without cmd.exe or PowerShell; a Claude command on
  Windows no longer leaves the card with a Stop button as if a background task ran; the
  setup example path matches the system; secrets.env saved with a BOM (PowerShell 5.1)
  keeps its first line.
- An approval card, a setup step or a card edit lost to one network blip is sent again
  (the request waited forever). An agent's own slash command (`/model`) is passed without
  the bot's file note, which the agent read as the command's arguments.
- Models: the footer names the model the turn really ran on (it showed the model that
  used the most tokens in the session). Cursor's context line shows the tokens of the
  turn instead of a wrong percentage. Over "Ask me" the bot no longer changes your
  Cursor's default model for good, and says when Cursor does not offer the chosen model
  instead of silently using another. A model choice is no longer erased when Pro could
  not load at startup.
- The "starting…" progress card no longer disappears when the agent answers first: the
  card itself becomes the answer (the end-of-turn line still notifies).
- Fixes from the live E2E: Stop also ends the agent's background commands; a task sent
  after such a Stop is no longer lost; an answer that mentions "401" or rate limits no
  longer reads as "not logged in" or a usage limit; the context line shows the real
  context, not a sum over the turn; a logged-out Codex shows only the login notice; the
  LaunchAgent starts the bot again after a crash (not after Quit or stop).
- /claude, /cursor and /codex show the home panel; Settings lists the current choices
  (its buttons were cut); a typed folder in setup updates the list in place; Pro shows
  files with the right code language.
- "Always allow" works like Claude Code: a chained command needs a rule for every part, so
  "Always" on `ls && python3 x` no longer lets `ls && rm -rf y` through. An agent answer
  that contains a code block is no longer sent twice.
- Folders and Files show dot folders like `.github` the same way and hide only clutter
  (`.git`, `.DS_Store`, `__pycache__`, `node_modules`); `TG_AGENT_HIDE` changes the list.
- "Always allow" for file tools covers one folder (`Read in ~/proj`), not every file on
  the Mac. Claude reads the files you send the bot without asking (`--add-dir`).
- Setup has two more steps: permissions ("Ask me" with Allow / Deny buttons, or "Allow
  everything" for all agents) and folders (only your projects, or any folder with Pro).
  Both can be changed later in ⚙️ Settings.
- License: the core is Fair Source, FSL-1.1-MIT (each release becomes MIT two years after
  it ships). It replaces MIT before the repository goes public. README states that free
  features never move to Pro.
- Install: `kickagents` command (`bin/kickagents`: setup, start, stop, restart, status,
  version) and a Homebrew formula in `packaging/homebrew/` for the kickagents/tap tap. The
  one-line installer at kickagents.com/install checks SHA256SUMS and asks for Apple's
  Command Line Tools before touching python3.
- Menu bar icon: the kickagents mark instead of a paper plane.
- Button panel (`/menu`, also `/start`): project, agent, new session, settings, diagnostics,
  help and Pro, edited in place. The command menu shows 7 entries instead of 20; the other
  commands still work when typed.
- A task sent while no agent is active is no longer lost: the bot starts a new session, or
  keeps the task and asks for the missing project or agent, then runs it. Right after setup
  the chat is active, so the first message is the first task.
- Buttons survive restarts and stale taps: project buttons carry an index plus a path
  fingerprint, outdated buttons redraw the current menu, double taps act once.
- The installer's token check and bot branding honour `TG_AGENT_API_BASE` like the bot.
- Progress card: one message per task, edited in place (agent, project, elapsed time, the
  latest steps) with a Stop button; the answer comes as its own message (it notifies), the
  card stays as a short record. `TG_AGENT_PROGRESS=messages` brings back the old stream.
- Approve / Deny from the phone. Claude asks while it runs (Allow, Deny, "Always allow
  `git push` here"), with a reminder and a 10-minute timeout that denies. Cursor and Codex
  cannot ask headless: they now run restricted, and the bot lists what they skipped with
  "Allow and continue" (resumes the session with those actions allowed for one run).
  `TG_AGENT_APPROVALS=0` restores the old full-auto mode.
- macOS app (`~/Applications/kickagents.app`, built by the installer on the Mac, no Apple
  account needed): menu bar status with Start / Stop / Restart, setup with a token check and
  a QR code for pairing, logs with tokens masked, open at login.
- Usage-limit and login messages no longer advertise Pro.
- Quieter phone: the progress card, the footer and "new session" lines arrive without a
  sound; answers, permission requests and errors still notify.
- Telegram 429 on progress edits: the card waits as long as Telegram asks.
- getUpdates 409: a webhook left on the bot is removed; another copy polling the same token
  is explained to the owner (once an hour) instead of silent errors.
- Long project lists are paged (8 per page) and open on the current project.
- macOS app: dimmed icon and a notification when the bot stops without being asked to.
- A restart no longer sends the setup wizard again (at most every 12 hours).
- Formatting and history: the stream looks as it did before the progress card. Steps are
  rendered like any message (a command is a highlighted code block, nothing shortened)
  and the agent's own words come as normal formatted messages, in order. The live steps
  message carries the agent, project, elapsed time and Stop and is edited in place; when
  the agent speaks it becomes the plain step message. The last words are the answer and
  the only message that notifies.
- Cursor asks in the chat while it runs (over ACP, `bin/acp_bridge.py`): Allow continues the
  same run instead of starting a new one. The first Cursor turn after this update starts a
  new session (old `-p` sessions cannot be loaded over ACP). With `TG_AGENT_SANDBOX=1` Cursor
  keeps the old restricted mode.
- Quick buttons under the text field, like @BotFather: 🏠 Menu, 🆕 New session, 📂 Folders
  (📁 Projects in the free edition), ⏹ Stop. Only the exact labels act as buttons.
  `TG_AGENT_KEYBOARD=0` turns them off.
- Folders: `/cd` and `/ls` are in the command menu with Pro, the panel has 📂 Folders and
  🗂 Files, and ⚙️ Settings → 🧭 All folders turns whole-disk navigation on or off (saved,
  no restart). With all folders open, ⬆️ Up goes above the project root. Setup keeps free
  navigation on instead of switching it off.
- Cursor sessions picked in /resume continue the way they were made: older chats keep the
  `-p` mode, new ones use ACP (the two cannot load each other's history).
- /resume (Pro): readable names instead of session ids (the agent's own title for Claude,
  new Cursor sessions and Codex threads, else the start of the first message), grouped by
  Today / Yesterday / Earlier with the time and first message in italics, short numbered
  buttons, and ◀️ ▶️ paging through the whole history (8 per page; a typed number works on
  any page).
  Claude sessions of projects with dots, underscores or spaces in the path are found.
- Setup lists git projects by when they were last worked on (commit, checkout, fetch),
  labelled "name · ~/parent".
- Fixed: a damaged state file (`chats: null`, a bad journal key) stopped the bot at startup;
  Codex `file_change` with `changes: null` and a huge `resets_at` crashed the turn; the Linux
  installer failed at the end when `USER` was not set.
- Tests: ShellCheck over the shell scripts, a bot-token canary across real flows, CI runs
  `tests/run.sh`; the suite passes on Python 3.8 (Linux) and 3.9 (macOS).
- Tests: the fake Bot API checks every call against the official Bot API spec snapshot
  (`tests/contract/`), refuses identical edits and double answers like Telegram, and lets
  tests press only buttons the bot sent; replays of real Claude and Cursor streams
  (`tests/fixtures/`); opt-in real-Telegram E2E in Telegram's test environment
  (`tests/e2e/`); `tests/run.sh` runs the suite with leaks as errors; `.coveragerc`.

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
