# End-to-end tests

## The tiers

| Tier | Where | Runs | Needs |
|---|---|---|---|
| Unit | `tests/test_*.py` | every run | nothing |
| Integration | `tests/integration/test_it_*.py` | every run (part of `discover`) | nothing: local fake Bot API, fake agent CLIs, temp `HOME` |
| User journeys | `tests/integration/test_it_journeys.py` | every run | as above |
| Live CLIs | `tests/integration/test_it_live.py` | opt-in, `KICKAGENTS_LIVE=1` or `=claude,codex` | logged-in agent CLIs, a few tokens |
| Real Telegram | `tests/e2e/test_real_telegram.py` | opt-in, `KICKAGENTS_E2E=1` | a test-environment account and bot (below) |

The **journeys** follow one user through a whole story in one chat against the real bot
process: first run (pairing, setup wizard, first task, restart with what setup saved), a
working day (tool use, an approval, a generated file, a masked secret, Stop, the chat free
again), secret files (masked copy, key never sent, the real file only on a tap) and crash
recovery (SIGKILL mid-run, the owner is told, the dead Stop button is removed, the agent
keeps running, old menu buttons still work). They are hermetic and take about 10 seconds.

The **real-Telegram tier** runs the same kind of journeys through Telegram's test servers.
It catches what a fake cannot: real rendering limits, rate limits, button and edit
semantics, deep links. Agents stay fake, so it spends no tokens.

## One command

```
bash tests/e2e/run_all.sh                      # unit + integration + journeys
KICKAGENTS_E2E=1 bash tests/e2e/run_all.sh     # + real Telegram (after the setup below)
KICKAGENTS_LIVE=claude bash tests/e2e/run_all.sh   # + one real Claude call (haiku)
bash tests/e2e/run_all.sh --only journeys      # one suite
```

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
