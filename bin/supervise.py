#!/usr/bin/env python3
"""Keep the bot running where there is no launchd or systemd (Windows).

What launchd's KeepAlive and start.sh do on macOS, in plain Python:

- reads secrets.env into the bot's environment (start.sh `source`s it);
- runs bin/bot.py and restarts it: right away after exit 75 (a Pro update asks for it),
  after a short pause when it crashed, never after a clean exit 0 (Quit, `start.ps1 stop`);
- writes the bot's output to logs/bot.out.log and logs/bot.err.log;
- keeps its own pid in logs/supervisor.pid so start.ps1 can stop it;
- runs once: a second copy exits at once (logs/supervisor.lock);
- stays stopped after `start.ps1 stop`: that writes logs/stopped, and while it exists the
  scheduled task's runs (at login, every 5 minutes) exit at once; `start.ps1 start`
  removes it. The console run (`start.ps1 terminal`, --console) ignores it.

Windows runs it with pythonw.exe (no console window) from a per-user scheduled task that
install.ps1 registers: at login and every 5 minutes, so it comes back if it ever dies. Usage: pythonw bin/supervise.py [--once] [--console]
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import envfile, oscompat  # noqa: E402

RESTART_EXIT = 75            # the bot asks for a restart (Pro update)
CRASH_PAUSE_SEC = 10         # like launchd's ThrottleInterval
MAX_PAUSE_SEC = 300          # a bot that keeps crashing is retried every 5 minutes
STABLE_SEC = 120             # a run this long resets the pause
MAX_LOG_BYTES = 5_000_000


def log_dir():
    d = os.path.join(ROOT, "logs")
    os.makedirs(d, exist_ok=True)
    return d


def stop_marker():
    """logs/stopped: written by `start.ps1 stop`, removed by `start.ps1 start`."""
    return os.path.join(log_dir(), "stopped")


def bot_env(base=None):
    """The bot's environment: this process's, plus secrets.env, plus UTF-8 output (a
    redirected Windows console is cp1252, which cannot print the bot's emoji)."""
    env = dict(os.environ if base is None else base)
    env.update(envfile.read(os.path.join(ROOT, "secrets.env")))
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("TG_AGENT_SECRETS_FILE", os.path.join(ROOT, "secrets.env"))
    return env


def _rotate(path):
    try:
        if os.path.getsize(path) > MAX_LOG_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def run_once(python=None, console=False):
    """Run the bot until it exits. Returns its exit code. `console`: output stays in this
    window (start.ps1 terminal) instead of the log files."""
    argv = [python or sys.executable, os.path.join(ROOT, "bin", "bot.py")]
    if console:
        return subprocess.call(argv, cwd=ROOT, env=bot_env())
    d = log_dir()
    out_path, err_path = os.path.join(d, "bot.out.log"), os.path.join(d, "bot.err.log")
    _rotate(out_path)
    _rotate(err_path)
    with open(out_path, "a", encoding="utf-8") as out, open(err_path, "a", encoding="utf-8") as err:
        p = subprocess.Popen(argv, cwd=ROOT, env=bot_env(), stdout=out, stderr=err,
                             stdin=subprocess.DEVNULL, **oscompat.run_kwargs())
        return p.wait()


def next_pause(code, ran_sec, pause):
    """(stop?, seconds to wait) after the bot exited with `code` after `ran_sec`."""
    if code == 0:
        return True, 0
    if code == RESTART_EXIT:
        return False, 0
    if ran_sec >= STABLE_SEC:
        pause = 0
    return False, min(max(pause * 2, CRASH_PAUSE_SEC), MAX_PAUSE_SEC)


def main(argv=None, run=run_once, sleep=time.sleep, clock=time.monotonic):
    argv = sys.argv[1:] if argv is None else argv
    if "--console" in argv and run is run_once:
        run = lambda: run_once(console=True)  # noqa: E731
    if "--console" not in argv and os.path.exists(stop_marker()):
        return 0                      # stopped by the owner: the login task must not restart it
    lock = oscompat.lock_single(os.path.join(log_dir(), "supervisor.lock"))
    if lock is None:                  # already running (the login task fires every 5 min)
        return 0
    pid_path = os.path.join(log_dir(), "supervisor.pid")
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    pause = 0
    try:
        while True:
            started = clock()
            code = run()
            if "--once" in argv:
                return code
            stop, pause = next_pause(code, clock() - started, pause)
            if stop:
                return 0
            if pause:
                sleep(pause)
    finally:
        try:
            os.remove(pid_path)
        except OSError:
            pass
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
