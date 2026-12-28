"""What differs between macOS/Linux and Windows, in one place.

Everything else in the bot is the same on every system. On macOS and Linux these helpers do
exactly what the code did before (process groups, `ps`, Unix sockets, chmod); Windows gets
its own branch:

- starting an agent: its own process group, no console window;
- Stop: the run's Job Object (else `taskkill /T /F`) ends the agent and everything it
  started; a bot crash or restart leaves the agents running, as on macOS and Linux;
- the approvals channel: Unix socket, or on Windows 127.0.0.1 TCP (every request still
  carries the run's random key);
- npm shims (`codex.cmd`): run `node <script>` directly, never through cmd.exe, so a task
  text with `&`, `|` or `%` can never become a command.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import sys

IS_WINDOWS = os.name == "nt"

SIGTERM = signal.SIGTERM
SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)    # Windows has no SIGKILL

_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000


def popen_kwargs():
    """Popen arguments that start an agent detached from the bot, so Stop can end it and
    everything it started without touching the bot."""
    if IS_WINDOWS:
        return {"creationflags": _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW}
    return {"start_new_session": True}


def run_kwargs():
    """subprocess.run arguments for short helper commands (no console window on Windows)."""
    return {"creationflags": _CREATE_NO_WINDOW} if IS_WINDOWS else {}


# -- Stop ---------------------------------------------------------------------------------

def descendants(pid):
    """Every process started under `pid` (children, grandchildren...), from `ps`."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found.append(child)
                stack.append(child)
    return found


# Windows: each agent run gets a Job Object. Everything the agent starts stays in the job
# (no breakaway), so Stop ends the whole tree even when a parent already exited (taskkill /T
# misses those). The job has no "kill on job close": if the bot itself dies or restarts,
# the agents keep running and may finish, as on macOS and Linux (their own session there).
# taskkill stays as the fallback.
_JOBS: dict = {}                              # pid -> (Popen, job handle)


def _kernel32():
    import ctypes
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _new_job():
    """A plain job, no limits: it only groups the run's processes for Stop."""
    from ctypes import wintypes
    k = _kernel32()
    k.CreateJobObjectW.restype = wintypes.HANDLE
    return k.CreateJobObjectW(None, None) or None


def track(proc):
    """Put a just-started agent (Popen) into its own job (Windows; elsewhere nothing to do:
    the process group does this job). Best effort: without a job Stop uses taskkill.
    Closing the job handle (run finished, bot exits) does not end the processes in it."""
    if not IS_WINDOWS:
        return
    for pid, (p, _job) in list(_JOBS.items()):        # finished runs: free their jobs
        if p.poll() is not None:
            _close_job(pid)
    try:
        from ctypes import wintypes
        job = _new_job()
        if job and _kernel32().AssignProcessToJobObject(wintypes.HANDLE(job),
                                                        wintypes.HANDLE(int(proc._handle))):
            _JOBS[proc.pid] = (proc, job)
        elif job:
            _kernel32().CloseHandle(wintypes.HANDLE(job))
    except Exception:  # noqa: BLE001 - never fail a run over this
        pass


def _close_job(pid, terminate=False):
    entry = _JOBS.pop(pid, None)
    if entry is None:
        return False
    try:
        from ctypes import wintypes
        k = _kernel32()
        if terminate:
            k.TerminateJobObject(wintypes.HANDLE(entry[1]), 1)
        k.CloseHandle(wintypes.HANDLE(entry[1]))      # no kill on close: only Stop ends it
    except Exception:  # noqa: BLE001
        return False
    return True


def _kill_tree_windows(pid):
    """Without the run's job: taskkill /T follows the parent links Windows keeps, /F does
    not wait for the process to agree (console agents have no window to close)."""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       timeout=15, **run_kwargs())
    except (OSError, subprocess.SubprocessError):
        pass


def kill_tree(pid, sig=SIGKILL):
    """Stop an agent and everything it started. The agent runs in its own process group,
    but an agent may put a background command in a group of its own (Claude's
    `run_in_background` does), which a plain killpg missed: `sleep 60` kept running after
    Stop. The tree is read before anything is killed, while the parent links still exist.
    The bot's own group is never signalled. On Windows there are no signals to choose
    from: the tree is ended."""
    if IS_WINDOWS:
        if not _close_job(pid, terminate=True):
            _kill_tree_windows(pid)
        return
    tree = descendants(pid)
    own = os.getpgid(0)
    groups = set()
    for p in [pid] + tree:
        try:
            g = os.getpgid(p)
        except (ProcessLookupError, PermissionError, OSError):
            continue
        if g != own:
            groups.add(g)
    for g in groups:
        try:
            os.killpg(g, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    for p in tree:                       # a child that shares the bot's group, just in case
        try:
            if os.getpgid(p) == own:
                os.kill(p, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_INVALID_PARAMETER = 87                 # OpenProcess on a pid that does not exist


def pid_alive(pid):
    """True if a process with this pid exists, False if it surely does not, None when the
    system does not say. Read-only: never signals or ends anything (on Windows
    `os.kill(pid, 0)` would END the process, so it is not used there). A True may be
    another process that got the same pid later."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if IS_WINDOWS:
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                           # exists, another user's
    except OSError:
        return None
    return True


def _pid_alive_windows(pid):
    try:
        import ctypes
        from ctypes import wintypes
        k = _kernel32()
        k.OpenProcess.restype = wintypes.HANDLE
        h = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False if ctypes.get_last_error() == _ERROR_INVALID_PARAMETER else None
        try:
            code = wintypes.DWORD()
            if not k.GetExitCodeProcess(wintypes.HANDLE(h), ctypes.byref(code)):
                return None
            return code.value == _STILL_ACTIVE
        finally:
            k.CloseHandle(wintypes.HANDLE(h))
    except Exception:  # noqa: BLE001 - a question, never a failure
        return None


def kill_group(pid, sig=SIGTERM):
    """End one helper started with popen_kwargs() (Pro's recovery and usage probes)."""
    if IS_WINDOWS:
        _kill_tree_windows(pid)
        return
    try:
        os.killpg(os.getpgid(pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass



def kill_session(pid):
    """POSIX: hard-kill a process that leads its own session (the detached supervisor) with
    everything in its group, or the process alone if it has no group of its own."""
    if IS_WINDOWS:
        _kill_tree_windows(pid)
        return
    try:
        os.killpg(pid, SIGKILL)
    except OSError:
        try:
            os.kill(pid, SIGKILL)
        except OSError:
            pass


def detach_session():
    """POSIX: leave the terminal's session, so closing it sends no SIGHUP. No-op on Windows."""
    if IS_WINDOWS:
        return
    try:
        os.setsid()
    except OSError:
        pass                      # already a session leader


def on_terminate(handler):
    """POSIX: call `handler(signum, frame)` on SIGTERM; returns the old handler, or None on
    Windows (no SIGTERM delivery there)."""
    if IS_WINDOWS:
        return None
    return signal.signal(signal.SIGTERM, handler)

# -- the approvals channel ----------------------------------------------------------------

TCP_PREFIX = "tcp:"


def listen(path):
    """A listening socket for the approvals channel. Returns (socket, address the helpers
    connect to): the Unix socket path, or on Windows `tcp:127.0.0.1:<port>`."""
    if IS_WINDOWS or not hasattr(socket, "AF_UNIX"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))               # loopback only, a free port
        sock.listen(16)
        return sock, f"{TCP_PREFIX}127.0.0.1:{sock.getsockname()[1]}"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    os.chmod(path, 0o600)
    sock.listen(16)
    return sock, path


def connect(address, timeout=None):
    """Connect to an address from listen() (the approvals socket the helpers use)."""
    if address.startswith(TCP_PREFIX):
        host, port = address[len(TCP_PREFIX):].rsplit(":", 1)
        return socket.create_connection((host, int(port)), timeout=timeout)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if timeout is not None:
        sock.settimeout(timeout)
    sock.connect(address)
    return sock


# -- files --------------------------------------------------------------------------------

def make_private(path, mode=0o600):
    """Owner-only access. macOS/Linux: chmod. On Windows chmod only sets read-only, so the
    file (or folder) gets an owner-only ACL instead: this user and SYSTEM, nothing
    inherited. Under the user's profile (%USERPROFILE%) that is already the default and
    nothing is run; a manual install elsewhere (C:\\kickagents) would otherwise let other
    local users read secrets.env. Never raises on Windows: a failure is logged."""
    if IS_WINDOWS:
        if not _in_profile(path):
            _private_acl(path)
        return
    os.chmod(path, mode)


_SYSTEM_SID = "*S-1-5-18"
_USER: list = []                              # cached "*<SID>" or "DOMAIN\\user"


def _in_profile(path):
    profile = os.environ.get("USERPROFILE", "")
    if not profile:
        return False
    try:
        p = os.path.normcase(os.path.abspath(path))
        base = os.path.normcase(os.path.abspath(profile)).rstrip("\\/")
    except (OSError, ValueError):
        return False
    return p.startswith(base + os.sep) or p.startswith(base + "/")


def _current_user():
    """The account to grant, as `*<SID>` (independent of the system language), from
    `whoami /user`; else DOMAIN\\user from the environment; else None."""
    if _USER:
        return _USER[0]
    who = None
    try:
        out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                             text=True, timeout=10, **run_kwargs()).stdout
        m = re.search(r'"(S-1-[0-9-]+)"', out or "")
        if m:
            who = "*" + m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    if who is None:
        name = os.environ.get("USERNAME", "")
        domain = os.environ.get("USERDOMAIN", "")
        if name:
            who = f"{domain}\\{name}" if domain else name
    if who:
        _USER.append(who)
    return who


def _private_acl(path):
    """icacls: drop inherited entries, full control for this user and SYSTEM only."""
    try:
        user = _current_user()
        if not user:
            raise OSError("cannot tell the current user")
        inherit = "(OI)(CI)" if os.path.isdir(path) else ""
        r = subprocess.run(["icacls", path, "/inheritance:r",
                            "/grant:r", f"{user}:{inherit}(F)", f"{_SYSTEM_SID}:{inherit}(F)"],
                           capture_output=True, text=True, timeout=15, **run_kwargs())
        if r.returncode != 0:
            raise OSError((r.stderr or r.stdout or "").strip() or f"exit {r.returncode}")
        return True
    except Exception as e:  # noqa: BLE001 - never stop the bot over this
        try:
            sys.stderr.write(f"kickagents: could not make {path} private (icacls): {e}\n")
        except Exception:  # noqa: BLE001
            pass
        return False


def birth_time(st):
    """When the file was created, from an os.stat result, or None when the system does not
    say. macOS and BSD: always (`st_birthtime`). Windows: Python 3.12+ only (older ones put
    the creation time in `st_ctime`, which we do not guess from). Linux: None (statx is not
    exposed by `os.stat`). Callers must not treat a modification time as a birth time."""
    born = getattr(st, "st_birthtime", None)
    return float(born) if born else None


_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{n}" for p in ("COM", "LPT")
                                                  for n in range(1, 10)}


def safe_filename(name):
    """A file name this system can create, for names that come from outside (Telegram
    attachments). macOS and Linux: unchanged (any character but `/` and NUL is fine; the
    caller already took the basename). Windows: `< > : " / \\ | ? *` and control
    characters become `_` (`:` would otherwise write an NTFS alternate data stream),
    trailing dots and spaces go, and a reserved device name (CON, NUL, COM1...) gets a
    leading `_`."""
    if not IS_WINDOWS:
        return name.replace("\x00", "_")
    name = _BAD_NAME_CHARS.sub("_", name).rstrip(". ")
    if name.split(".", 1)[0].upper() in _RESERVED_NAMES:
        name = "_" + name
    return name


# -- the Windows command line --------------------------------------------------------------

# CreateProcess takes at most 32767 characters of command line. A longer one fails with
# "The filename or extension is too long" (WinError 206), which Python raises as
# FileNotFoundError: it read as "CLI not found". A little room is kept.
CMDLINE_LIMIT = 32000


def cmdline_length(argv):
    """Length of the command line Windows builds from argv (quoting included)."""
    return len(subprocess.list2cmdline([str(a) for a in argv]))


def cmdline_too_long(argv):
    """On Windows: the command line length when it is over CMDLINE_LIMIT, else 0.
    Elsewhere always 0 (argv is passed as is, the limits are far higher)."""
    if not IS_WINDOWS:
        return 0
    n = cmdline_length(argv)
    return n if n > CMDLINE_LIMIT else 0


# -- the bot ends with its supervisor -----------------------------------------------------

_JOB_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
_JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_EXTENDED_LIMIT_INFORMATION = 9


def end_with_this_process(proc):
    """Windows: put the just-started bot (Popen) into a job that Windows closes, and so
    ends the bot, when this process dies, even by `taskkill /F`. Otherwise the login task
    starts a new supervisor and a second bot next to the orphan, and both fight over
    Telegram's updates. Whatever the bot starts (agents, helpers) silently leaves the job,
    so a supervisor crash never ends a running agent (each agent gets its own job, see
    track()). Returns the job handle (keep it while the bot runs, then close_handle()),
    or None: not Windows, or the job could not be set up (best effort)."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _Basic),
                        ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k = _kernel32()
        job = _new_job()
        if not job:
            return None
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = (_JOB_LIMIT_KILL_ON_JOB_CLOSE
                                                 | _JOB_LIMIT_SILENT_BREAKAWAY_OK)
        ok = k.SetInformationJobObject(wintypes.HANDLE(job), _JOB_EXTENDED_LIMIT_INFORMATION,
                                       ctypes.byref(info), ctypes.sizeof(info))
        if ok and k.AssignProcessToJobObject(wintypes.HANDLE(job),
                                             wintypes.HANDLE(int(proc._handle))):
            return job
        k.CloseHandle(wintypes.HANDLE(job))
    except Exception:  # noqa: BLE001 - never fail a start over this
        pass
    return None


def close_handle(handle):
    """Close a handle from end_with_this_process() (Windows; None is fine)."""
    if handle is None or not IS_WINDOWS:
        return
    try:
        from ctypes import wintypes
        _kernel32().CloseHandle(wintypes.HANDLE(handle))
    except Exception:  # noqa: BLE001
        pass


# -- one copy only -------------------------------------------------------------------------

def lock_single(path):
    """Hold an exclusive lock on `path` for the life of this process. Returns the open file
    (keep it), or None when another process holds it: two copies of the bot would fight
    over Telegram's updates (409 Conflict). The OS drops the lock when the process dies."""
    f = open(path, "a+")
    try:
        if IS_WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


# -- starting agent CLIs ------------------------------------------------------------------

# npm's cmd-shim: `"%_prog%"  "%dp0%\node_modules\@openai\codex\bin\codex.js" %*`
_SHIM_SCRIPT = re.compile(r'"%~?dp0%?\\([^"]+?\.(?:js|cjs|mjs))"', re.IGNORECASE)


def resolve_argv(argv):
    """argv ready for Popen. On macOS/Linux unchanged. On Windows the program is looked
    up with PATHEXT (`claude` -> claude.exe), and an npm `.cmd` shim is replaced by
    `node <script>`: running a .cmd hands the whole line to cmd.exe, which would treat
    `&`, `|` or `%VAR%` in a task text as commands. A batch file that is not an npm shim
    is refused (ValueError) for the same reason. A `.py` file runs with this Python."""
    if not IS_WINDOWS or not argv:
        return list(argv)
    if argv[0].lower().endswith(".py") and os.path.isfile(argv[0]):
        return [sys.executable] + list(argv)          # a Python script (wrappers, tests)
    found = shutil.which(argv[0]) or argv[0]
    if not found.lower().endswith((".cmd", ".bat")):
        return [found] + list(argv[1:])
    cursor = _cursor_launch(found)
    if cursor:
        return cursor + list(argv[1:])
    script = _shim_script(found)
    if script is None:
        raise ValueError(f"{found} is a batch file; set the agent's .exe path instead")
    node = os.path.join(os.path.dirname(found), "node.exe")
    if not os.path.isfile(node):
        node = shutil.which("node") or "node"
    return [node, script] + list(argv[1:])


# Cursor's Windows install: %LOCALAPPDATA%\cursor-agent\{cursor-agent,agent}.cmd start
# PowerShell, which runs versions\<newest>\node.exe index.js. The same is done here without
# cmd.exe or PowerShell (version names: 2026.12.15-abc123 or 2026.12.15-10-20-30-abc123).
_CURSOR_VERSION = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})(?:-(\d{2})-(\d{2})-(\d{2}))?-[a-f0-9]+$")


def _cursor_launch(cmd_path):
    """[node.exe, index.js] of the newest Cursor CLI behind its .cmd launcher, else None."""
    base = os.path.dirname(cmd_path)
    if not os.path.isfile(os.path.join(base, "cursor-agent.ps1")):
        return None
    if os.path.isfile(os.path.join(base, "node.exe")):
        return [os.path.join(base, "node.exe"), os.path.join(base, "index.js")]
    newest = None
    try:
        names = os.listdir(os.path.join(base, "versions"))
    except OSError:
        return None
    for name in names:
        m = _CURSOR_VERSION.match(name)
        folder = os.path.join(base, "versions", name)
        if not m or not os.path.isfile(os.path.join(folder, "node.exe")):
            continue
        key = tuple(int(g or 0) for g in m.groups())
        if newest is None or key > newest[0]:
            newest = (key, folder)
    if newest is None:
        return None
    return [os.path.join(newest[1], "node.exe"), os.path.join(newest[1], "index.js")]


def _shim_script(cmd_path):
    try:
        with open(cmd_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    m = _SHIM_SCRIPT.search(text)
    if not m:
        return None
    rel = m.group(1).replace("\\", os.sep)
    script = os.path.normpath(os.path.join(os.path.dirname(cmd_path), rel))
    return script if os.path.isfile(script) else None
