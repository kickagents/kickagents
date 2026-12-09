# Real-Telegram E2E tests (opt-in)

Everything else in `tests/` runs against a local fake Bot API. This tier drives the real bot
process through **real Telegram**, as a user would: a user account (MTProto, Telethon) talks
to a bot, taps inline buttons and reads edited messages. It catches what a fake cannot: real
rendering limits, rate limits, button and edit semantics, deep links.

It runs in **Telegram's test environment** (separate test servers, test accounts, its own
@BotFather), so no real account is at risk and nothing touches production. The agents stay
fake (`tests/integration/fake_agent.py`), so no tokens are spent.

Never in CI from forks; run it locally or on a self-hosted runner, at most nightly.

## One-time setup

1. Create an app at <https://my.telegram.org> (API development tools): you get `api_id`
   and `api_hash`. Keep them out of the repo.
2. A dev-only virtualenv for the driver (the bot itself stays stdlib-only):

   ```
   python3 -m venv ../.venv-e2e && ../.venv-e2e/bin/pip install telethon
   ```

3. Create the test account and the test bot (stored in `~/.kickagents-e2e/`, mode 0600):

   ```
   KICKAGENTS_E2E_API_ID=... KICKAGENTS_E2E_API_HASH=... ../.venv-e2e/bin/python tests/e2e/setup_env.py
   ```

   It signs in a test-environment account (phone `99966<dc><4 digits>`, the login code is
   the DC number five times), asks the test @BotFather for a new bot and saves the session
   and the bot token.

## Run

```
KICKAGENTS_E2E=1 ../.venv-e2e/bin/python -m unittest tests.e2e.test_real_telegram -v
```

Rules the tests follow (from the research in `bot-sales/reports/Тестирование Telegram бота.md`):

- wait on events with a deadline, never fixed sleeps; at least 1 s between user actions;
  on `FloodWaitError` sleep the time Telegram asks for;
- every run starts the bot with a fresh state directory and a one-time pairing code, and
  matches replies by a per-run nonce, so an old chat history never confuses a test;
- at most about 30 user actions per run.
