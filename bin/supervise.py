#!/usr/bin/env python3
"""Keep the bot running where there is no launchd or systemd (Windows, and Linux without a
systemd user manager: containers, WSL, some distros).

What launchd's KeepAlive and start.sh do on macOS, in plain Python:

- reads secrets.env into the bot's environment (start.sh `source`s it);
- runs bin/bot.py and restarts it: right away after exit 75 (a Pro update asks for it),
  never after a clean exit 0 (Quit, `start.ps1 stop`); after a crash it follows
  agentbot/crashguard.py (growing pauses, no restart on a wrong setting, a rejected token
  or another copy, a stop after 8 crashes in a row, the owner told once);
- writes the bot's output to logs/bot.out.log and logs/bot.err.log;
- keeps its own pid in logs/supervisor.pid so start.ps1 can stop it;
- runs once: a second copy exits at once (logs/supervisor.lock);
- stays stopped after `start.ps1 stop`: that writes logs/stopped, and while it exists the
  scheduled task's runs (at login, every 5 minutes) exit at once; `start.ps1 start`
  removes it. The console run (`start.ps1 terminal`, --console) ignores it.

Windows runs it with pythonw.exe (no console window) from a per-user scheduled task that
install.ps1 registers: at login and every 5 minutes, so it comes back if it ever dies.
Usage: pythonw bin/supervise.py [--once] [--console]

On Linux without systemd, `./start.sh daemon` runs it in the background with `--detach`
(its own session, so closing the terminal does not end it). There it stops cleanly on
SIGTERM: the bot is stopped first, then the supervisor exits without a restart.
`--status` prints the running supervisor's pid (exit 1: not running) and `--stop` stops
it; both go by the lock, so a stale pid file never names an unrelated process.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import crashguard, envfile, oscompat  # noqa: E402

RESTART_EXIT = crashguard.EXIT_RESTART    # the bot asks for a restart (Pro update)
CRASH_PAUSE_SEC = 10         # console runs (start.ps1 terminal): like launchd's ThrottleInterval
MAX_PAUSE_SEC = 300
STABLE_SEC = 120
MAX_LOG_BYTES = 5_000_000
STOP_WAIT_SEC = 15           # how long --stop waits for a clean exit before SIGKILL

_child = None                # the running bot (POSIX SIGTERM handler stops it)
_stopping = False


def log_dir():
    d = os.path.join(ROOT, "logs")
    os.makedirs(d, exist_ok=True)
    return d


def stop_marker():
    """logs/stopped: written by `start.ps1 stop`, removed by `start.ps1 start`."""
    return os.path.join(log_dir(), "stopped")


_mode = "restart"            # main() sets "once" for --once


def bot_env(base=None):
    """The bot's environment: this process's, plus secrets.env, plus UTF-8 output (a
    redirected Windows console is cp1252, which cannot print the bot's emoji)."""
    env = dict(os.environ if base is None else base)
    env.update(envfile.read(os.path.join(ROOT, "secrets.env")))
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("TG_AGENT_SECRETS_FILE", os.path.join(ROOT, "secrets.env"))
    # whether the bot exiting brings it back (Pro's "Restart now" asks): under --once
    # (start.ps1 terminal) this supervisor ends with the bot
    env["KICKAGENTS_SUPERVISOR"] = _mode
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
        global _child
        p = subprocess.Popen(argv, cwd=ROOT, env=bot_env(), stdout=out, stderr=err,
                             stdin=subprocess.DEVNULL, **oscompat.run_kwargs())
        _child = p
        job = oscompat.end_with_this_process(p)   # Windows: no orphan bot if we are killed
        try:
            return p.wait()
        finally:
            _child = None
            oscompat.close_handle(job)


class _SafeGuard:
    """crashguard, but a bug in it never stops the bot: a failed check means start."""

    def __init__(self, guard):
        self.guard = guard

    def _try(self, name, *args, **kw):
        try:
            return getattr(self.guard, name)(*args, **kw)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] crashguard {name} failed ({type(e).__name__}: {e})",
                  file=sys.stderr, flush=True)
            return True

    def before_start(self, sleep=time.sleep):
        return self._try("before_start", sleep=sleep)

    def after_exit(self, code):
        return self._try("after_exit", code)


def crash_guard():
    """The background runs follow crashguard: pauses that grow, no restart on a wrong
    setting, a rejected token or another copy, and a stop after 8 crashes in a row."""
    return _SafeGuard(crashguard.Guard(path=os.path.join(log_dir(), "crash-state.json")))


def next_pause(code, ran_sec, pause):
    """Console runs only: (stop?, seconds to wait) after the bot exited with `code` after
    `ran_sec`."""
    if code == 0:
        return True, 0
    if code == RESTART_EXIT:
        return False, 0
    if ran_sec >= STABLE_SEC:
        pause = 0
    return False, min(max(pause * 2, CRASH_PAUSE_SEC), MAX_PAUSE_SEC)


def _on_sigterm(_signum, _frame):
    """POSIX stop: end the bot, then let the loop return instead of restarting it. With no
    bot running (a crash pause), exit right away."""
    global _stopping
    _stopping = True
    child = _child
    if child is None or child.poll() is not None:
        raise SystemExit(0)
    try:
        child.terminate()
    except OSError:
        pass


def _pid_path():
    return os.path.join(log_dir(), "supervisor.pid")


def running_pid():
    """The pid of the running supervisor, or None. The lock decides whether one runs; the
    pid file only says which process it is."""
    lock = oscompat.lock_single(os.path.join(log_dir(), "supervisor.lock"))
    if lock is not None:
        lock.close()
        return None
    try:
        with open(_pid_path(), encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def stop(wait=STOP_WAIT_SEC, sleep=time.sleep, clock=time.monotonic):
    """POSIX: stop the running supervisor and its bot. Returns False if none was running."""
    pid = running_pid()
    if pid is None:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    deadline = clock() + wait
    while clock() < deadline:
        if running_pid() is None:
            return True
        sleep(0.2)
    # did not stop in time: end its whole session (supervisor, bot and the bot's group)
    oscompat.kill_session(pid)
    return True


def _loop(argv, run, sleep, clock, guard):
    """Run the bot until it should stay stopped. Returns the exit code of main()."""
    if guard is not None and not guard.before_start(sleep=sleep):
        return 0                      # stopped by crashguard (the login task fires every 5 min)
    pause = 0
    while True:
        started = clock()
        code = run()
        if "--once" in argv:
            return code
        if _stopping:
            return 0
        if guard is not None:
            if not guard.after_exit(code) or not guard.before_start(sleep=sleep):
                return 0
            continue
        done, pause = next_pause(code, clock() - started, pause)
        if done:
            return 0
        if pause:
            sleep(pause)


def main(argv=None, run=run_once, sleep=time.sleep, clock=time.monotonic, guard=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--status" in argv:
        pid = running_pid()
        if pid is None:
            return 1
        print(pid)
        return 0
    if "--stop" in argv:
        return 0 if stop() else 1
    if "--detach" in argv:
        oscompat.detach_session()     # closing the terminal must not end it
    global _mode
    _mode = "once" if "--once" in argv else "restart"
    if "--console" in argv and run is run_once:
        run = lambda: run_once(console=True)  # noqa: E731
    if "--console" not in argv and os.path.exists(stop_marker()):
        return 0                      # stopped by the owner: the login task must not restart it
    lock = oscompat.lock_single(os.path.join(log_dir(), "supervisor.lock"))
    if lock is None and "--detach" in argv:
        # start.sh polls --status while this starts, and each poll holds the lock for a
        # moment: try again briefly before deciding that another copy runs
        for _ in range(20):
            sleep(0.05)
            lock = oscompat.lock_single(os.path.join(log_dir(), "supervisor.lock"))
            if lock is not None:
                break
    if lock is None:                  # already running (the login task fires every 5 min)
        return 0
    pid_path = _pid_path()
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    old_handler = None
    if "--console" not in argv:
        old_handler = oscompat.on_terminate(_on_sigterm)
    if "--console" not in argv and "--once" not in argv and guard is None:
        guard = crash_guard()
    try:
        return _loop(argv, run, sleep, clock, guard)
    finally:
        if old_handler is not None:
            signal.signal(signal.SIGTERM, old_handler)
        try:
            os.remove(pid_path)
        except OSError:
            pass
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
