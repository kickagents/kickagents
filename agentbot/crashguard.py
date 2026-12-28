"""What happens when the bot exits: one policy for systemd, launchd and bin/supervise.py.

- A setting in secrets.env is wrong (exit 78) or Telegram rejects the token (exit 77): no
  restart, it would fail the same way. The owner is told once what to fix, and the bot
  starts again by itself when secrets.env changes.
- Another copy of the bot keeps Telegram's updates (exit 76): no restart; the owner is
  told to stop the other copy. The next login or `start` tries again.
- Any other crash (a bug, a broken Python): restart after 10 s, then 20, 40... up to
  5 minutes. A run of 10 minutes or more resets the count. After 8 crashes in a row the
  bot stays stopped ("gave up") until the next login or `start`, and the owner is told once.
- Exit 0 (Quit, stop) and exit 75 (a Pro update asks for a restart) are not crashes.

Network problems, 429 and Telegram's 5xx never get here: the bot waits them out itself.

State lives in logs/crash-state.json next to the bot. `start.sh start` / `start.ps1 start`
remove it (the owner asked for a fresh start). The service managers call the CLI:

    python3 bin/crashguard.py before-start     # waits the pause; exit 3 = stay stopped
    python3 bin/crashguard.py after-exit CODE  # exit 0 = may restart, 3 = stay stopped
    python3 bin/crashguard.py config-changed   # exit 0 = a fatal stop ended: start it
    python3 bin/crashguard.py status           # what stopped it, if anything

The pauses can be shortened for tests: KICKAGENTS_CRASH_BASE_SEC, _MAX_SEC, _STABLE_SEC,
_GIVE_UP (environment or secrets.env).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
import time
import urllib.request

from . import config, envfile, oscompat

EXIT_RESTART = 75            # the bot asks for a restart (Pro update)
EXIT_CONFLICT = 76           # another copy keeps Telegram's updates
EXIT_TOKEN = 77              # Telegram rejected the token (401)
EXIT_CONFIG = 78             # a wrong setting (sysexits EX_CONFIG)
FATAL = {EXIT_CONFIG: "config", EXIT_TOKEN: "token", EXIT_CONFLICT: "conflict"}
CLEAN = {0, 130, 143}        # exit 0, Ctrl+C, SIGTERM: a stop, not a crash

BASE_SEC = 10                # first pause after a crash (launchd's ThrottleInterval)
MAX_SEC = 300                # the pause doubles up to 5 minutes
STABLE_SEC = 600             # a run this long resets the count (as Kubernetes does)
GIVE_UP = 8                  # crashes in a row before it stays stopped

STAY_STOPPED = 3             # CLI exit code

MESSAGES = {
    "config": ("a setting in secrets.env is wrong (the log line above says which). Fix it: "
               "the bot starts again by itself when secrets.env changes."),
    "token": ("Telegram rejected the bot token (revoked or mistyped). Put the token from "
              "@BotFather into secrets.env (TG_BOT_TOKEN): the bot starts again by itself."),
    "conflict": ("another copy of this bot keeps getting the messages (another computer, an "
                 "old install, a terminal window). Stop it, then start this one again "
                 "(./start.sh daemon, on Windows start.ps1 start) or log in again."),
    "gave-up": ("it crashed {crashes} times in a row, so it stays stopped instead of "
                "restarting forever. See the logs; it starts again at the next login or "
                "when you start it (./start.sh daemon, on Windows start.ps1 start)."),
}


def _now():
    return time.time()


def state_path(root=config.ROOT):
    return os.path.join(config.app_dir(root), "logs", "crash-state.json")


def secrets_path(root=config.ROOT):
    return os.environ.get("TG_AGENT_SECRETS_FILE") or os.path.join(config.app_dir(root),
                                                                    "secrets.env")


def _settings(root=config.ROOT):
    """The environment over secrets.env (what the bot itself would see)."""
    values = envfile.read(secrets_path(root))
    values.update(os.environ)
    return values


def _knob(values, name, default):
    try:
        return max(0, int(float(values.get(f"KICKAGENTS_CRASH_{name}", default))))
    except ValueError:
        return default


def secrets_fingerprint(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


class Guard:
    def __init__(self, root=config.ROOT, clock=_now, notify=None, login=None, path=None):
        self.root = root
        self.path = path or state_path(root)
        self.clock = clock
        self.values = _settings(root)
        self.base = _knob(self.values, "BASE_SEC", BASE_SEC)
        self.max = _knob(self.values, "MAX_SEC", MAX_SEC)
        self.stable = _knob(self.values, "STABLE_SEC", STABLE_SEC)
        self.give_up = max(1, _knob(self.values, "GIVE_UP", GIVE_UP))
        self.notify = notify or self._notify
        self.login = oscompat.login_id() if login is None else login

    # -- state file --
    def load(self):
        """The state, or {} when the file is missing, broken or holds wrong types."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        for key in ("started", "resume_at", "crashes"):
            if key in data and (isinstance(data[key], bool)
                                or not isinstance(data[key], (int, float))
                                or not math.isfinite(data[key])):
                return {}
        if not 0 <= data.get("crashes", 0) <= 1000 or data.get("crashes", 0) != int(
                data.get("crashes", 0)):
            return {}
        if "stopped" in data and not isinstance(data["stopped"], dict):
            return {}
        return data

    def save(self, data):
        """Best effort: a full disk or a read-only folder must never keep the bot down."""
        try:
            self._save(data)
        except OSError as e:
            print(f"[warn] cannot save {self.path}: {e}", file=sys.stderr, flush=True)

    def _save(self, data):
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".crash-state.", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- the policy --
    def pause(self, crashes):
        """Seconds to wait before the next start after `crashes` crashes in a row."""
        if crashes <= 0:
            return 0
        return min(self.base * 2 ** min(crashes - 1, 30), self.max)

    def stopped(self, data=None):
        """The stop that still holds, or None. A fatal stop ends when secrets.env changed;
        "conflict" and "gave-up" also end at the next login (login id differs, or is not
        known on this system: then only a login or `start` runs this at all)."""
        data = self.load() if data is None else data
        stop = data.get("stopped")
        if not isinstance(stop, dict):
            return None
        if stop.get("secrets") != secrets_fingerprint(secrets_path(self.root)):
            return None
        if stop.get("kind") in ("conflict", "gave-up"):
            if self.login is None or stop.get("login") != self.login:
                return None
        return stop

    def before_start(self, sleep=time.sleep):
        """Returns False when the bot must stay stopped; otherwise waits out the pause
        that is still left and notes the start time."""
        data = self.load()
        if data.get("stopped"):
            if self.stopped(data) is not None:
                return False
            data = {}                        # the stop ended: a fresh count
        # never longer than the longest pause: a wall clock that jumped back must not
        # turn 10 s into hours
        wait = min(data.get("resume_at", 0) - self.clock(), self.max)
        if wait > 0:
            sleep(wait)
        data["started"] = self.clock()
        self.save(data)
        return True

    def after_exit(self, code):
        """Record how the bot ended. Returns True if it may be restarted."""
        if code < 0:                         # Popen: killed by signal N
            code = 128 - code
        data = self.load()
        if self.stopped(data) is not None:
            # the start that just ended was told to stay stopped (systemd's last restart
            # after "gave up" exits 0 here): keep the stop as it is
            return False
        now = self.clock()
        ran = now - data.get("started", now)
        if code in CLEAN:                    # stopped on purpose: it worked, start afresh
            self.save({})
            return False
        if ran >= self.stable:
            data["crashes"] = 0
        if code == EXIT_RESTART:             # asked for: start again right away
            data.pop("resume_at", None)
            self.save(data)
            return True
        if code in FATAL:
            self._stop(data, FATAL[code])
            return False
        data["crashes"] = data.get("crashes", 0) + 1
        data["resume_at"] = now + self.pause(data["crashes"])
        if data["crashes"] >= self.give_up:
            self._stop(data, "gave-up")
            return False
        self.save(data)
        return True

    def _stop(self, data, kind):
        data["stopped"] = {"kind": kind, "at": self.clock(), "login": self.login,
                           "secrets": secrets_fingerprint(secrets_path(self.root))}
        data["crashes"] = data.get("crashes", 0)
        self.save(data)
        text = "kickagents stopped: " + MESSAGES[kind].format(crashes=data["crashes"])
        print(f"[error] {text}", file=sys.stderr, flush=True)
        self.notify(kind, text)

    def describe(self):
        """Why it is stopped, for `status`: the stop as recorded (the next start decides
        whether it still holds, e.g. after a login)."""
        data = self.load()
        stop = data.get("stopped")
        if not isinstance(stop, dict) or stop.get("kind") not in MESSAGES:
            return ""
        return "kickagents stopped: " + MESSAGES[stop["kind"]].format(
            crashes=data.get("crashes", 0))

    # -- telling the owner (once per stop) --
    def _notify(self, kind, text):
        oscompat.notify("kickagents stopped", text)
        if kind != "token":                  # with a rejected token Telegram is no way
            self._tell_owners(text)

    def _tell_owners(self, text):
        token = self.values.get("TG_BOT_TOKEN", "").strip()
        ids = [x for x in self.values.get("TG_ALLOWED_USER_IDS", "").replace(",", " ").split()
               if x.strip().lstrip("-").isdigit()]
        if not token or not ids:
            return
        base = (self.values.get("TG_AGENT_API_BASE", "").strip()
                or "https://api.telegram.org").rstrip("/")
        test = "test/" if self.values.get("TG_AGENT_API_TEST", "") in ("1", "true") else ""
        for cid in ids:
            body = json.dumps({"chat_id": int(cid), "text": "⚠️ " + text}).encode()
            req = urllib.request.Request(f"{base}/bot{token}/{test}sendMessage", data=body,
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=10).close()
            except Exception:  # noqa: BLE001 - best effort, the log line is there
                pass


def clear(root=config.ROOT):
    """The owner started (or stopped) it by hand: forget crashes and stops."""
    for path in (state_path(root), os.path.join(os.path.dirname(state_path(root)),
                                                "crash-fallback.json")):
        try:
            os.remove(path)
        except OSError:
            pass


def _exit_code(arg, environ):
    """The bot's exit code from the CLI argument, or from systemd's ExecStopPost variables
    (EXIT_CODE=exited|killed|dumped, EXIT_STATUS=number or signal name)."""
    if arg not in (None, "", "systemd"):
        return int(arg)
    how, status = environ.get("EXIT_CODE", ""), environ.get("EXIT_STATUS", "")
    if how == "exited" and status.lstrip("-").isdigit():
        return int(status)
    if how in ("killed", "dumped"):
        return 143 if status in ("TERM", "INT", "15", "2") else 128 + 9
    return 0                                 # systemctl stop before the bot ran


def exec_bot(argv, guard=None, execv=os.execvp):
    """systemd's `start.sh service`: wait out the pause in this process, then become the
    bot (exec), so the service's main process is always one process (a stop during the
    pause leaves nothing behind) and the bot keeps it. Returns 0: stay stopped."""
    try:
        guard = guard or Guard()
        if not guard.before_start():
            return 0
    except Exception as e:  # noqa: BLE001 - a crashguard bug must never keep the bot down
        print(f"[warn] crashguard failed ({type(e).__name__}: {e}), starting the bot anyway",
              file=sys.stderr, flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    execv(argv[0], argv)
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else ""
    if cmd == "exec-bot":
        return exec_bot(argv[1:])
    guard = Guard()
    if cmd == "before-start":
        return 0 if guard.before_start() else STAY_STOPPED
    if cmd == "after-exit":
        code = _exit_code(argv[1] if len(argv) > 1 else None, os.environ)
        return 0 if guard.after_exit(code) else STAY_STOPPED
    if cmd == "config-changed":
        data = guard.load()
        return 0 if data.get("stopped") and guard.stopped(data) is None else STAY_STOPPED
    if cmd == "status":
        text = guard.describe()
        if text:
            print(text)
        return 0
    if cmd == "clear":
        clear()
        return 0
    print("usage: crashguard.py before-start|exec-bot ARGV...|after-exit CODE|config-changed|"
          "status|clear",
          file=sys.stderr)
    return 2
