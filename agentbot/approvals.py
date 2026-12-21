"""Approve or deny an agent's tool call from Telegram.

Claude Code asks through `helpers/approval_mcp.py` (its `--permission-prompt-tool`), which
connects to the broker's Unix socket with the run's random key. The broker sends the owner
a card ("🔐 Claude wants to run: ...") with Allow / Deny / Always buttons, marks the progress
card as waiting, reminds once, and denies on timeout. "Always" stores a rule for this chat
and project for the bot's lifetime (e.g. `Bash: git push`, `Read in ~/proj`), so the same kind of call passes
without asking again.

The socket lives in a private 0700 temp directory and every request must carry the key of a
live run, so other users on the machine and finished runs cannot inject decisions. The
directory name carries the bot's pid (`kickagents-approvals-<pid>-<random>`): it is removed
on a normal exit, and a bot that was killed leaves one behind that the next start removes.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import secrets
import shlex
import stat
import sys
import tempfile
import threading
import time

from . import helpers, oscompat

logger = logging.getLogger(__name__)

BROKER = None                     # the app's broker (set by App.run); None in unit tests
REMIND_AFTER_SEC = 120
PREVIEW_CHARS = 700
REQUEST_ID_BYTES = 6              # `ap:<12 hex>:y`: unique across restarts, far below 64 bytes
READ_TIMEOUT_SEC = 30             # a client that connects must send its request by then
MAX_CONNECTIONS = 32              # open requests at once; more are refused right away
BUSY = "kickagents has too many open approval requests: not allowed this time, try again."
DIR_PREFIX = "kickagents-approvals-"
SOCKET_NAME = "approve.sock"
# `<prefix><pid>-<mkdtemp suffix>`: mkdtemp uses lowercase letters, digits and `_`
_DIR_NAME = re.compile(re.escape(DIR_PREFIX) + r"([0-9]{1,10})-[a-z0-9_]{1,32}")


# Like Claude Code: a rule names one program (`Bash: git push`), and a chained command
# (`ls -la && python3 t.py`) is allowed by rules only when every part is. So "Always" on
# that call stores `Bash: ls` and `Bash: python3`, and `ls && rm -rf x` still asks: `rm`
# was never allowed. Parts the bot cannot check safely get no rule at all and are asked
# every time: command substitution (`$(...)`, backticks, quotes included), redirections
# (`>`, `<`) and line breaks.
_UNCHECKABLE = re.compile(r"`|\$\(|[<>\n\r]")
_OPERATORS = {"&&", "||", ";", "|", "&", ";;", "|&"}
# harmless redirections that are not file writes: `2>&1`, `>/dev/null`, `2>/dev/null`
_HARMLESS = re.compile(r"(?<!\S)\d?>&\d(?!\S)|(?<!\S)\d?>\s*/dev/null(?!\S)")


# Programs that run another command or a script given to them (`bash -c ...`, `python3 x.py`,
# `env X=1 rm ...`, `sudo ...`, `xargs rm`, `npm run x`): a rule for one of them would allow
# anything at all for the rest of the bot's life, so they get no "Always" (asked every time,
# like the uncheckable parts above). See runs_other_commands for the exact cases.
_WRAPPERS = frozenset((
    # shells and shell built-ins that run their arguments
    "sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "busybox",
    "env", "eval", "exec", "command", "builtin", "source", ".", "xargs", "parallel",
    # run a command as another user, in another place or under a supervisor
    "sudo", "doas", "su", "pkexec", "runas", "chroot", "nohup", "timeout", "nice", "time",
    "watch", "stdbuf", "unbuffer", "caffeinate", "arch", "script", "flock", "setsid",
    "systemd-run", "nix-shell", "ssh", "gdb", "lldb", "open", "start", "wsl",
    # interpreters and runtimes (a script or an inline program)
    "node", "nodejs", "npx", "deno", "bun", "bunx", "uvx", "perl", "ruby", "php", "lua",
    "tclsh", "java", "rscript", "julia", "swift", "dotnet", "osascript",
    "awk", "gawk", "mawk", "nawk", "vim", "nvim", "vi", "ex", "emacs",
    "pwsh", "powershell", "cmd", "iex", "invoke-expression", "start-process",
))
_PYTHON = re.compile(r"python[0-9.]*w?|py|pypy[0-9.]*")
_FIND_ACTIONS = frozenset(("-exec", "-execdir", "-ok", "-okdir", "-delete"))
# tools whose subcommand runs a package's script or an arbitrary program
_RUNNERS = frozenset(("npm", "pnpm", "yarn", "bun", "deno", "uv", "poetry", "pipx", "pdm",
                      "hatch", "go", "cargo", "docker", "podman", "kubectl", "dotnet"))
_RUN_SUBCOMMANDS = frozenset(("run", "run-script", "exec", "dlx", "x", "shell"))
# a program named by a path, or a script file: the agent can rewrite it before the next run
_SCRIPT_SUFFIXES = (".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd", ".py", ".pl", ".rb",
                    ".js", ".mjs", ".ts")
# git options that come before the subcommand; those in _GIT_WITH_VALUE take the next word
_GIT_WITH_VALUE = frozenset(("-C", "-c", "--git-dir", "--work-tree", "--namespace",
                             "--super-prefix", "--config-env", "--exec-path", "--attr-source",
                             "--list-cmds"))
# ...and the ones that run commands: `-c alias.x='!cmd'`, `-c core.sshCommand=...`
_GIT_RUNS = ("-c", "--config-env", "--exec-path")


def _program_index(words):
    """Index of the program a simple command runs: the first word that is not
    `NAME=value`, or None."""
    for i, w in enumerate(words):
        if "=" in w and not w.startswith("-"):
            continue
        return i
    return None


def _program(words):
    """The program a simple command runs, without its folder (`/usr/bin/env` -> `env`) or a
    Windows `.exe`/`.cmd`/`.bat`."""
    i = _program_index(words)
    if i is None:
        return ""
    name = re.split(r"[\\/]", words[i])[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(ext):
            name = name[:-len(ext)]
    return name


def _git_split(args):
    """(global options, subcommand and its arguments) of the words after `git`."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        opt = args[i]
        i += 2 if opt in _GIT_WITH_VALUE else 1
    return args[:i], args[i:]


def runs_other_commands(words):
    """True when an "Always" rule for this command would allow arbitrary commands:
    - a shell, interpreter or wrapper (_WRAPPERS, python*);
    - a program named by a path (`./deploy.sh`, `/usr/local/bin/x`) or a script file;
    - `find` with -exec, -execdir, -ok, -okdir or -delete;
    - `npm run`, `pnpm dlx`, `uv run`, `go run`, `docker exec`, ... (_RUNNERS + _RUN_SUBCOMMANDS);
    - `git` with `-c`, `--config-env` or `--exec-path` before the subcommand."""
    i = _program_index(words)
    if i is None:
        return False
    word, prog, rest = words[i], _program(words), words[i + 1:]
    if prog in _WRAPPERS or _PYTHON.fullmatch(prog):
        return True
    if "/" in word or "\\" in word or word.lower().endswith(_SCRIPT_SUFFIXES):
        return True
    if prog == "find":
        return any(w in _FIND_ACTIONS for w in rest)
    if prog in _RUNNERS:
        sub = next((w for w in rest if not w.startswith("-")), "")
        return sub.lower() in _RUN_SUBCOMMANDS
    if prog == "git":
        options, _ = _git_split(rest)
        return any(o == r or o.startswith(r + "=") for o in options for r in _GIT_RUNS)
    return False


def _head(words, raw):
    """`git push` from `git push origin main` (also `git -C /p --no-pager push`), `make`
    from `FOO=1 make`."""
    words = [w for w in words if "=" not in w or w.startswith("-")]
    if words and words[0] == "git":
        words = ["git"] + _git_split(words[1:])[1]
    head = [w for w in words[:2] if w and w[0] not in "-|&;<>$(\"'"]
    if len(head) == 2 and not head[1].replace("-", "").replace("_", "").isalnum():
        head = head[:1]
    return " ".join(head) or raw.split()[0]


def command_parts(cmd):
    """The simple commands of a shell line, split at && || ; | &. None when a part cannot
    be checked safely (see _UNCHECKABLE) or the quoting does not parse."""
    cmd = _HARMLESS.sub(" ", cmd)
    if _UNCHECKABLE.search(cmd):
        return None
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return None
    parts, cur = [], []
    for tok in tokens:
        if tok in _OPERATORS:
            if cur:
                parts.append(cur)
            cur = []
        elif set(tok) <= set(";&|"):
            return None                               # an operator we do not know
        else:
            cur.append(tok)
    if cur:
        parts.append(cur)
    return parts or None


# File tools are allowed per folder, like Claude Code's "allow reading from this folder":
# "Always" on `Read ~/proj/a.py` stores `Read in ~/proj`, which covers that folder and its
# subfolders only. A bare `Read` rule would let the agent read any file, ~/.ssh included.
_PATH_KEYS = ("file_path", "notebook_path", "path")
_SEARCH_TOOLS = ("Glob", "Grep", "LS")
# an absolute folder: /Users/me/proj, or on Windows C:\Users\me\proj and \\server\share
_FOLDER_RULE = re.compile(r"^(\S+) in (/.*|[A-Za-z]:[\\/].*|\\\\.*)$")


def _folder(tool_input, cwd):
    """The folder a file tool works in: the file's folder, or the searched folder itself."""
    for key in _PATH_KEYS:
        v = tool_input.get(key)
        if isinstance(v, str) and v.strip():
            p = os.path.expanduser(v.strip())
            if not os.path.isabs(p):
                if not cwd:
                    return None
                p = os.path.join(cwd, p)
            p = os.path.realpath(p)
            if key == "path" and os.path.isdir(p):
                return p
            return os.path.dirname(p)
    return None


def _short(path):
    home = os.path.realpath(os.path.expanduser("~"))
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def rules_for(tool, tool_input, cwd=None):
    """The 'always allow' rules a call needs: one per program for shell tools
    (`Bash: git push`), the folder for file tools (`Read in /Users/me/proj`), the tool name
    for everything else. None when the call can never be allowed by a rule (see
    command_parts, and runs_other_commands for shells and interpreters): it is asked every
    time, with Allow and Deny only."""
    if not isinstance(tool_input, dict):
        return (tool,)
    cmd = tool_input.get("command")
    if not (isinstance(cmd, str) and cmd.strip()):
        if any(isinstance(tool_input.get(k), str) and tool_input[k].strip()
               for k in _PATH_KEYS):
            folder = _folder(tool_input, cwd)
            return (f"{tool} in {folder}",) if folder else None
        if tool in _SEARCH_TOOLS and cwd:             # no path: it searches the project
            return (f"{tool} in {os.path.realpath(cwd)}",)
        return (tool,)
    parts = command_parts(cmd)
    if parts is None or any(runs_other_commands(words) for words in parts):
        return None
    rules = []
    for words in parts:
        rule = f"{tool}: {_head(words, ' '.join(words))}"
        if rule not in rules:
            rules.append(rule)
    return tuple(rules)


def covered(rule, allowed):
    """True when a stored rule allows `rule`: the same rule, or for a folder rule the same
    tool in a parent folder."""
    if rule in allowed:
        return True
    m = _FOLDER_RULE.match(rule)
    if not m:
        return False
    tool, folder = m.groups()
    for other in allowed:
        o = _FOLDER_RULE.match(other)
        if o and o.group(1) == tool:
            parent = o.group(2)
            if folder == parent or folder.startswith(parent.rstrip(os.sep) + os.sep):
                return True
    return False


def rule_for(tool, tool_input, cwd=None):
    """One label for the rules of a call (`Bash: ls, python3`, `Read in ~/proj`), or None."""
    rules = rules_for(tool, tool_input, cwd)
    if not rules:
        return None
    if len(rules) == 1:
        m = _FOLDER_RULE.match(rules[0])
        return f"{m.group(1)} in {_short(m.group(2))}" if m else rules[0]
    return f"{tool}: " + ", ".join(r.split(": ", 1)[1] for r in rules)


def preview(tool, tool_input):
    """Short, readable description of the call. Long commands keep head and tail."""
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "url", "query", "pattern"):
            v = tool_input.get(key)
            if isinstance(v, str) and v.strip():
                text = v.strip()
                break
        else:
            text = json.dumps(tool_input, ensure_ascii=False)
    else:
        text = str(tool_input)
    if len(text) > PREVIEW_CHARS:
        half = PREVIEW_CHARS // 2
        text = text[:half] + " … " + text[-half:]
    return text


def _remove_dir(path):
    """Remove a broker directory: only the socket file and the folder itself, never
    following links. Anything unexpected inside keeps the folder (rmdir fails). False if it
    is still there."""
    try:
        for name in os.listdir(path):
            if name != SOCKET_NAME:
                return False
            entry = os.path.join(path, name)
            if stat.S_ISDIR(os.lstat(entry).st_mode):
                return False
            os.unlink(entry)          # a socket, file or link: unlink never follows it
        os.rmdir(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def remove_stale_dirs(tmp=None):
    """Remove the broker directories earlier runs of the bot left in the temp folder when
    they were killed: only `kickagents-approvals-<pid>-...` folders (not links) of this user
    whose bot process is gone and that hold nothing but the socket. Returns the removed
    paths. Never raises."""
    removed = []
    tmp = tmp or tempfile.gettempdir()
    try:
        names = os.listdir(tmp)
    except OSError:
        return removed
    uid = getattr(os, "getuid", lambda: None)()
    for name in names:
        m = _DIR_NAME.fullmatch(name)
        if not m:
            continue
        pid = int(m.group(1))
        path = os.path.join(tmp, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or (uid is not None and st.st_uid != uid):
            continue                  # a link or a file, or another user's
        if pid == os.getpid() or oscompat.pid_alive(pid) is not False:   # unsure: keep
            continue
        if _remove_dir(path):
            removed.append(path)
    return removed


class Request:
    def __init__(self, rid, run, tool, tool_input):
        self.id, self.run, self.tool, self.input = rid, run, tool, tool_input
        cwd = getattr(run, "cwd", None)
        self.rules = rules_for(tool, tool_input, cwd)
        self.rule = rule_for(tool, tool_input, cwd)
        self.done = threading.Event()
        self.allow = False
        self.reason = ""
        self.message_id = None


class Run:
    def __init__(self, key, chat_id, cwd, agent, card):
        self.key, self.chat_id, self.cwd, self.agent, self.card = key, chat_id, cwd, agent, card


class ApprovalBroker:
    def __init__(self, tg, timeout_sec=600, remind_sec=REMIND_AFTER_SEC):
        self.tg = tg
        self.timeout_sec = timeout_sec
        self.remind_sec = remind_sec
        self.lock = threading.Lock()
        self.runs = {}                # key -> Run
        self.requests = {}            # id -> Request (pending only)
        self.rules = {}               # (chat_id, cwd) -> set of rules
        remove_stale_dirs()
        self.dir = tempfile.mkdtemp(prefix=f"{DIR_PREFIX}{os.getpid()}-")
        atexit.register(self.close)   # a killed bot leaves it: the next start removes it
        oscompat.make_private(self.dir, 0o700)
        self.path = os.path.join(self.dir, SOCKET_NAME)
        self.sock = None
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    # -- lifecycle --
    def start(self):
        # a Unix socket, or on Windows 127.0.0.1 TCP; `path` is what the helpers connect to
        self.sock, self.path = oscompat.listen(self.path)
        threading.Thread(target=self._accept, daemon=True, name="approvals").start()
        return self

    def close(self):
        atexit.unregister(self.close)
        try:
            if self.sock:
                self.sock.close()
        finally:
            _remove_dir(self.dir)

    # -- runs --
    def register(self, chat_id, cwd, agent, card=None):
        key = secrets.token_hex(16)
        with self.lock:
            self.runs[key] = Run(key, chat_id, os.path.realpath(cwd or "."), agent, card)
        return key

    def unregister(self, key):
        with self.lock:
            run = self.runs.pop(key, None)
            pending = [r for r in self.requests.values() if r.run is run]
        for req in pending:
            self._resolve(req, False, "The task ended.", "⏹ The task ended before an answer.")

    def env(self, key):
        return {"KICKAGENTS_APPROVAL_SOCKET": self.path, "KICKAGENTS_APPROVAL_KEY": key}

    def claude_argv(self, key):
        """Extra `claude` arguments that route permission prompts to this broker."""
        server = helpers.path("approval_mcp")
        config = {"mcpServers": {"kickagents": {"command": sys.executable, "args": [server],
                                                "env": self.env(key)}}}
        return ["--mcp-config", json.dumps(config),
                "--permission-prompt-tool", "mcp__kickagents__approve"]

    def pending_for(self, chat_id):
        with self.lock:
            return [r for r in self.requests.values() if r.run.chat_id == chat_id]

    # -- socket side --
    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            if not self.slots.acquire(blocking=False):      # a flood: never pile up threads
                logger.warning("approvals: too many open requests, one refused")
                self._refuse_busy(conn)
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _refuse_busy(conn):
        """Say why before closing, so the agent hears "busy", not "the owner denied"."""
        with conn:
            try:
                conn.settimeout(1)
                conn.sendall((json.dumps({"allow": False, "message": BUSY}) + "\n").encode())
            except OSError:
                pass

    def _serve(self, conn):
        with conn:
            try:
                # a local client that connects and sends nothing must not hold a thread
                conn.settimeout(READ_TIMEOUT_SEC)
                buf = b""
                while not buf.endswith(b"\n") and len(buf) < 1_000_000:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                msg = json.loads(buf.decode("utf-8") or "{}")
                if not isinstance(msg, dict):
                    raise ValueError("the request is not a JSON object")
                key, tool_input = msg.get("key"), msg.get("input")
                allow, reason = self.ask(key if isinstance(key, str) else "",
                                         str(msg.get("tool_name") or ""), tool_input or {})
                conn.sendall((json.dumps({"allow": allow, "message": reason}) + "\n").encode())
            except (OSError, ValueError) as e:
                logger.warning("approvals: %s", e)
            finally:
                self.slots.release()

    # -- the decision --
    def ask(self, key, tool, tool_input):
        """Block until the owner decides. Returns (allow, reason for a denial)."""
        with self.lock:
            run = self.runs.get(key)
            if run is None:
                return False, "This request does not belong to a running task."
            rules = self.rules.get((run.chat_id, run.cwd), set())
            req = Request(None, run, tool, tool_input)
            if req.rules and all(covered(r, rules) for r in req.rules):
                return True, ""
            req.id = self._new_id()
            self.requests[req.id] = req
        self._send_card(req)
        self._set_waiting(run, True)
        reminded = False
        deadline = time.monotonic() + self.timeout_sec
        while not req.done.wait(1.0):
            now = time.monotonic()
            if not reminded and now >= deadline - self.timeout_sec + self.remind_sec:
                reminded = True
                self.tg.send(run.chat_id, f"🔔 {run.agent} is waiting for your decision above.")
            if now >= deadline:
                mins = max(1, self.timeout_sec // 60)
                self._resolve(req, False, "No answer from the owner in time.",
                              f"⌛ No answer in {mins} min: denied.")
                break
        self._set_waiting(run, bool(self.pending_for(run.chat_id)))
        return req.allow, req.reason

    def _new_id(self):
        """A random id for the `ap:<id>:...` buttons (called under the lock). A counter would
        restart at 1 with the bot, so an old card's button could answer a new request."""
        while True:
            rid = secrets.token_hex(REQUEST_ID_BYTES)
            if rid not in self.requests:
                return rid

    def _send_card(self, req):
        run = req.run
        text = (f"🔐 {run.agent} wants to use {req.tool}:\n\n{preview(req.tool, req.input)}\n\n"
                f"📁 {os.path.basename(run.cwd) or run.cwd}")
        rows = [[{"text": "✅ Allow", "callback_data": f"ap:{req.id}:y"},
                 {"text": "❌ Deny", "callback_data": f"ap:{req.id}:n"}]]
        if req.rules:                             # not for calls no rule can cover
            rows.append([{"text": f"✅ Always allow {req.rule}"[:100],
                          "callback_data": f"ap:{req.id}:a"}])
        markup = {"inline_keyboard": rows}
        # a question: this one notifies
        req.message_id = self.tg.send_card(run.chat_id, text, markup, silent=False)

    def _set_waiting(self, run, waiting):
        card = run.card
        if card is not None:
            card.waiting = "waiting for your approval" if waiting else ""
            try:
                card.update(force=True)
            except Exception as e:  # a card glitch must not block a decision
                logger.warning("approvals card: %s", e, exc_info=True)

    def _resolve(self, req, allow, reason, card_text):
        with self.lock:
            if req.done.is_set():
                return False
            self.requests.pop(req.id, None)
            req.allow, req.reason = allow, reason
            req.done.set()
        if req.message_id:
            text = (f"{card_text}\n\n{req.run.agent} · {req.tool}:\n"
                    f"{preview(req.tool, req.input)}")
            self.tg.edit_message(req.run.chat_id, req.message_id, text, None)
        return True

    def on_callback(self, cbq, chat_id, data):
        """`ap:<id>:y|n|a` from the owner. Answers the callback query."""
        cbq_id = cbq.get("id")
        try:
            _, rid, choice = data.split(":", 2)
        except ValueError:
            self.tg.answer_cbq(cbq_id)
            return
        with self.lock:
            req = self.requests.get(rid)
        if req is None or req.run.chat_id != chat_id:
            self.tg.answer_cbq(cbq_id, "This request has already been answered")
            msg = cbq.get("message") or {}
            if req is None and msg.get("message_id"):
                self.tg.edit_message(chat_id, msg["message_id"],
                                     (msg.get("text") or "🔐 Request") + "\n\n(already answered)",
                                     None)
            return
        if not req.message_id:
            # tapped before send_card returned (a slow reply from Telegram): the card is the
            # message the button sits on, so it still gets its "Allowed"/"Denied" text
            req.message_id = (cbq.get("message") or {}).get("message_id")
        if choice == "a" and req.rules:
            with self.lock:
                self.rules.setdefault((chat_id, req.run.cwd), set()).update(req.rules)
            done = self._resolve(req, True, "", f"✅ Allowed, and from now on: {req.rule}")
            self.tg.answer_cbq(cbq_id, "Always allowed" if done else None)
        elif choice in ("y", "a"):
            done = self._resolve(req, True, "", "✅ Allowed")
            self.tg.answer_cbq(cbq_id, "Allowed" if done else None)
        else:
            done = self._resolve(req, False, "The owner denied this.", "❌ Denied")
            self.tg.answer_cbq(cbq_id, "Denied" if done else None)

    def forget_rules(self, chat_id):
        with self.lock:
            for k in [k for k in self.rules if k[0] == chat_id]:
                del self.rules[k]
