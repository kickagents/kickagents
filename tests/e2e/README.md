# End-to-end tests

## The tiers

| Tier | Where | Runs | Needs |
|---|---|---|---|
| Unit | `tests/test_*.py` | every run | nothing |
| Integration | `tests/integration/test_it_*.py` | every run (part of `discover`) | nothing: local fake Bot API, fake agent CLIs, temp `HOME` |
| User journeys | `tests/integration/test_it_journeys.py` | every run | as above |
| Live CLIs | `tests/integration/test_it_live.py` | opt-in, `KICKAGENTS_LIVE=1` or `=claude,codex` | logged-in agent CLIs, a few tokens |
| Live pass^k | `test_it_live.py` `LivePassK` | opt-in, `KICKAGENTS_LIVE_K=3` with `KICKAGENTS_LIVE` | as above, a few cents |
| Stream drift | `tests/fixtures/record.py --check` | opt-in, `KICKAGENTS_FIXTURES_CHECK=1` | logged-in agent CLIs, a few tokens |
| Real Telegram | `tests/e2e/test_real_telegram.py` | opt-in, `KICKAGENTS_E2E=1` | a test-environment account and bot (below) |
| Service, Linux | `tests/e2e/service/run_linux.sh` | opt-in, `KICKAGENTS_SERVICE=linux` | Docker (systemd as PID 1 in a container) |
| Service, macOS | `tests/e2e/service/macos_inside.sh` | by hand, inside a macOS VM or test user | a GUI login (launchd's `gui/<uid>`) |
| Service, Windows | `tests/e2e/service/windows_inside.ps1` | by hand, inside the `kick-win` VM | a fresh VM snapshot |
| System Python | `tests/e2e/system_python.sh` | opt-in, `KICKAGENTS_SYSTEM_PYTHON=1` | macOS's `/usr/bin/python3` (3.9) |

The **journeys** follow one user through a whole story in one chat against the real bot
process: first run (pairing, setup wizard, first task, restart with what setup saved), a
working day (tool use, an approval, a generated file, a masked secret, Stop, the chat free
again), secret files (masked copy, key never sent, the real file only on a tap) and crash
recovery (SIGKILL mid-run, the owner is told, the dead Stop button is removed, the agent
keeps running, old menu buttons still work). They are hermetic and take about 10 seconds.

The **real-Telegram tier** runs the same kind of journeys through Telegram's test servers.
It catches what a fake cannot: real rendering limits, rate limits, button and edit
semantics, deep links. Agents stay fake, so it spends no tokens.

## Catalog cases and where they live

Every case id of the E2E catalog (`CORE-E2E-NN`) is named in the docstring of its test.

| Case | What | Test |
|---|---|---|
| CORE-E2E-19 | Emoji, CJK and an open code block across 4096 UTF-16 units | `test_render_limits.py` `Utf16Split`, `integration/test_it_unicode.py` |
| CORE-E2E-20 | 500 seeded random texts with HTML/Markdown specials: never refused, nothing lost | `test_render_limits.py` `EntityFuzz` |
| CORE-E2E-21 | SIGKILL after update N, before the confirming getUpdates: N is not run twice | `integration/test_it_replay.py`, `test_navigation_persist.py` |
| CORE-E2E-22 | 429 with retry_after on editMessageText: no edit before the time, card closed | `integration/test_it_rate_limit.py`, `test_progress.py` `FlakyLineTests` |
| CORE-E2E-23 | `is_error` with subtype success, no result, exit 143, "Background tasks still running" | `integration/test_it_cli_edges.py` |
| CORE-E2E-24 | Cursor `--stream-partial-output`: text not doubled | `test_fixtures.py` (recorded `cursor-partial`) |
| CORE-E2E-25 | Refreshed recordings incl. a real Codex stream; drift check for nightly runs | `test_fixtures.py`, `fixtures/record.py --check` |
| CORE-E2E-26 | pass^3 per agent (file + answer), Claude cost under a cap | `integration/test_it_live.py` `LivePassK` |
| CORE-E2E-27 | The line to Telegram cut mid-stream (stdlib TCP proxy): answer once, no dead Stop | `integration/test_it_netcut.py`, `integration/netproxy.py` |
| CORE-E2E-28 | systemd: kill -9, restart limit, clean stop, `./start.sh stop`, reboot with linger | `service/run_linux.sh` (phases in `service/linux_inside.sh`) |
| CORE-E2E-36 | crashguard: a wrong setting and a rejected token stay stopped until secrets.env changes, a crash loop gives up after N crashes, the 5-minute task and launchd leave a stop alone, start runs it again | `service/run_linux.sh` (`guard`), `macos_inside.sh guard`, `windows_inside.ps1 guard` |
| CORE-E2E-29 | launchd: kill -9 after ThrottleInterval, no "Bootstrap failed: 5", after login | `service/macos_inside.sh` |
| CORE-E2E-30 | Task Scheduler: real `install.ps1`, `taskkill /F`, re-install, after login | `service/windows_inside.ps1` |
| CORE-E2E-31 | Install N-1, pair, install N over it: settings, pairing, session, one service | `service/run_linux.sh` (`install-old`, `pair`, `upgrade`) |
| CORE-E2E-32 | Uninstall as documented: no service, no PATH lines, the user's data stays | `service/run_linux.sh`, `macos_inside.sh`, `windows_inside.ps1` (`uninstall`) |
| CORE-E2E-33 | HOME with a space and a non-ASCII letter, a relative `KICKAGENTS_DIR` | `service/run_linux.sh` (`setup`, `install-old`) |
| CORE-E2E-34 | No token, pairing code, Pro key or agent secret in logs and state files | `integration/test_it_journeys.py` `assert_clean_logs` |
| CORE-E2E-35 | The whole suite on macOS's own `/usr/bin/python3` | `system_python.sh` |

## One command

```
bash tests/e2e/run_all.sh                      # unit + integration + journeys
KICKAGENTS_E2E=1 bash tests/e2e/run_all.sh     # + real Telegram (after the setup below)
KICKAGENTS_LIVE=claude bash tests/e2e/run_all.sh   # + one real Claude call (haiku)
bash tests/e2e/run_all.sh --only journeys      # one suite
```

More opt-in suites: `KICKAGENTS_LIVE_K=3` (pass^k, with `KICKAGENTS_LIVE`),
`KICKAGENTS_SERVICE=linux` (systemd in Docker, about 2 minutes), `KICKAGENTS_SYSTEM_PYTHON=1`
(macOS's Python 3.9) and `KICKAGENTS_FIXTURES_CHECK=1` (re-record and compare the stream
shapes). `--only NAME` runs one suite, opt-in or not.

It prints one line per suite (time and result) and keeps each suite's log in
`$KICKAGENTS_E2E_REPORTS` (default: a new temp folder). `KICKAGENTS_E2E_EXTRA` adds suites
that live outside this repository, `;`-separated shell commands run from the repo root.

## Rules every tier follows

- Wait on events with a deadline (`FakeTelegram.wait_for`, the audit log line of a finished
  request, "bot started" in the output), never on fixed sleeps. A test that needs a retry to
  pass is a broken test: fix or remove it, do not add retries.
- Hermetic by default: a temp `HOME`, a temp project, no network, no real agent CLI, no
  license server, Pro off. Each test talks as its own Telegram user, so tests do not share
  chat state.
- The fake Bot API is strict: every call is checked against the Bot API snapshot in
  `tests/contract/bot_api_spec.json`, and every pressed button must be answered exactly once.
- No secrets in the repo or in logs: the real-Telegram tier keeps its session and bot token
  in `~/.kickagents-e2e/config.json` (0600), outside the repo.

## Real Telegram: one-time setup

It runs in **Telegram's test environment** (separate test servers, test accounts, its own
@BotFather), so no real account is at risk and nothing touches production.
Never in CI from forks; run it locally or on a self-hosted runner, at most nightly.

1. Create an app at <https://my.telegram.org> (API development tools): you get `api_id`
   and `api_hash`. Keep them out of the repo.
2. A dev-only virtualenv for the driver (the bot itself stays stdlib-only):

   ```
   python3 -m venv ../.venv-e2e && ../.venv-e2e/bin/pip install telethon
   ```

   The runner looks for it at `../.venv-e2e/bin/python`; set `KICKAGENTS_E2E_PYTHON` to use
   another interpreter.

3. Create the test account and the test bot (stored in `~/.kickagents-e2e/`, mode 0600):

   ```
   KICKAGENTS_E2E_API_ID=... KICKAGENTS_E2E_API_HASH=... ../.venv-e2e/bin/python tests/e2e/setup_env.py
   ```

   It signs in a test-environment account (phone `99966<dc><4 digits>`, the login code is
   the DC number five times), asks the test @BotFather for a new bot and saves the session
   and the bot token.

## Real Telegram: run

```
KICKAGENTS_E2E=1 ../.venv-e2e/bin/python -m unittest tests.e2e.test_real_telegram -v
```

Rules the tests follow:

- wait on events with a deadline, never fixed sleeps; at least 1 s between user actions;
  on `FloodWaitError` sleep the time Telegram asks for;
- every run starts the bot with a fresh state directory and a one-time pairing code, and
  matches replies by a per-run nonce or message id, so an old chat history never confuses
  a test; a restart reads back `secrets.env` the way `start.sh` does;
- at most about 30 user actions per run.

## Service managers (launchd, systemd, Task Scheduler)

The unit tests check the installers with fake `launchctl` and `systemctl`. This tier runs
the real service manager, kills the real process and waits for the new PID. It never runs
on your own computer: each script refuses to run outside a container or VM.

**Linux, in Docker** (one command, about 2 minutes, the container is removed afterwards):

```
bash tests/e2e/service/run_linux.sh        # KEEP=1 keeps the container for a look
```

It builds a Debian image with systemd as PID 1, copies the working tree in as release N and
the newest tag as N-1, creates a user whose home has a space and a non-ASCII letter, and
runs the phases of `linux_inside.sh` against the fake Bot API (`fake_bot_api.py`, with a
control port the scripts drive) and a fake `claude`: install N-1 with a relative
`KICKAGENTS_DIR`, pair and finish the setup wizard, install N over it, then crash tests,
`docker restart` as the reboot (linger brings the bot back), and the documented uninstall
(`systemctl --user disable --now kickagents kickagents-config.path`; the folder and settings stay).

What it checks about crashes: the unit never restarts on exit 76/77/78 and reports every
exit to `agentbot/crashguard.py` (ExecStopPost); the `guard` phase shortens the pauses
(`KICKAGENTS_CRASH_*` in secrets.env) and walks through a wrong setting, a rejected token
(the fake Bot API answers 401 to another token), a fix through `kickagents-config.path`,
a crash loop that gives up, and `./start.sh daemon` starting it again. A SIGTERM to the bot is a clean stop and stays stopped. The same phases run in
the `kick-linux` VM: copy the code to `/opt/src`, N-1 to `/opt/old`, and run each phase as
root with `KICKAGENTS_SERVICE_VM=1`.

**macOS** (a VM, or a dedicated test user logged in to the desktop):

```
KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh install-and-crash
# log out and in again (or reboot)
KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh after-login
KICKAGENTS_SERVICE_VM=1 bash tests/e2e/service/macos_inside.sh uninstall
```

It installs into `~/kickagents-e2e` under its own label `com.kickagents.e2e`.

**Windows** (a fresh `kick-win` snapshot, run separately; stop the VM right after):

```
$env:KICKAGENTS_SERVICE_VM = "1"
powershell -NoProfile -ExecutionPolicy Bypass -File tests\e2e\service\windows_inside.ps1 install-and-crash
# sign out and in again
powershell -NoProfile -ExecutionPolicy Bypass -File tests\e2e\service\windows_inside.ps1 after-login
powershell -NoProfile -ExecutionPolicy Bypass -File tests\e2e\service\windows_inside.ps1 uninstall
```

It installs into `%LOCALAPPDATA%\kickagents-e2e` under its own task name `kickagents-e2e`.

`KICKAGENTS_TEST_SHELL=pwsh` runs `install.ps1` and `start.ps1` in PowerShell 7 instead of
5.1. Over ssh the session is elevated and the installer refuses to run as Administrator: run
each phase as a scheduled task with `-RunLevel Limited` in the signed-in session, and a VM
reboot (the VM signs in by itself) as the "sign out and in again". What the first VM run
found: quoted values with a comment kept their quotes on Windows, `$HOME` stayed as text, a
`taskkill /F` of the supervisor left an orphan bot next to the new one, and the follow-up
`taskkill` of that bot printed an ERROR on every stop.

## CLI stream recordings

`tests/fixtures/record.py` records what the real CLIs print, always on the cheapest models
(Claude haiku, Cursor gpt-5.4-nano, Codex with low effort); `codex-unauthorized` runs Codex
with an empty `CODEX_HOME`, so it is free and the same on every machine. `--check` records
into a temp folder and fails on a new event type or a vanished one that the backends need
(run it nightly, not in PR CI):

```
python3 tests/fixtures/record.py claude cursor codex       # re-record, then review the diff
python3 tests/fixtures/record.py --check                    # drift check, fixtures untouched
```
