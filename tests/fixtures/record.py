#!/usr/bin/env python3
"""Record real agent CLI streams as test fixtures (opt-in, spends a few tokens).

    python3 tests/fixtures/record.py [claude] [cursor] [codex]
    python3 tests/fixtures/record.py --check [claude] [cursor] [codex]

Each scenario runs the real CLI in a scratch project, scrubs paths, ids and anything that
looks like a secret, and writes tests/fixtures/streams/<agent>-<scenario>.jsonl plus
meta.json (CLI version, flags, date). tests/test_fixtures.py replays them through the real
backends. Re-record after a CLI update: `git diff tests/fixtures/streams/manifest.json`
shows new or vanished event types (the shape of the stream, not its text).

Always the cheapest models: Claude haiku, Cursor gpt-5.4-nano, Codex with low effort.
`codex-unauthorized` runs Codex with an empty CODEX_HOME (logged out): no tokens, the same
stream on every machine. The other Codex scenarios need `codex login`.

`--check` (CORE-E2E-25, nightly): records into a temp folder, leaves the fixtures alone and
compares the shape with manifest.json. A new or renamed event type, or a vanished one that
the backends need, fails (exit 1); a vanished optional type is only reported.
"""

import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(HERE, "streams")
sys.path.insert(0, ROOT)
from agentbot import redact  # noqa: E402

# --strict-mcp-config: only the servers we pass, never the recording machine's own
CLAUDE_FLAGS = ["--output-format", "stream-json", "--verbose", "--model", "haiku",
                "--strict-mcp-config"]
CURSOR_FLAGS = ["--output-format", "stream-json", "--trust", "--model", "gpt-5.4-nano-low"]
CODEX_FLAGS = ["--json", "-c", 'model_reasoning_effort="low"', "-c", 'approval_policy="on-request"']
# init events list the recording machine's setup: keep only what tests need
PRIVATE_INIT_KEYS = ("mcp_servers", "slash_commands", "skills", "plugins", "agents",
                     "output_style", "memory_paths", "apiKeySource")
SCENARIOS = {
    "claude": {
        "answer": (CLAUDE_FLAGS + ["--permission-mode", "acceptEdits"],
                   "Reply with exactly: PONG"),
        "tool": (CLAUDE_FLAGS + ["--permission-mode", "acceptEdits"],
                 "Read the file notes.md with the Read tool and reply with its first line only."),
        "permission": (CLAUDE_FLAGS + ["--permission-mode", "default"],
                       ("Use the Bash tool to run exactly: mkdir -p build_probe && echo made . "
                        "Then reply with the output only.")),
    },
    "cursor": {
        "answer": (CURSOR_FLAGS, "Reply with exactly: PONG"),
        "rejected": (CURSOR_FLAGS, "Run the shell command `touch probe.txt` and then reply DONE."),
        # CORE-E2E-24: every delta as its own assistant event, then the whole text again
        "partial": (CURSOR_FLAGS + ["--stream-partial-output"],
                    "Reply with exactly two short sentences about the sea."),
    },
    "codex": {
        "answer": (CODEX_FLAGS + ["-c", 'sandbox_mode="workspace-write"'],
                   "Reply with exactly: PONG"),
        "declined": (CODEX_FLAGS + ["-c", 'sandbox_mode="read-only"'],
                     "Run the shell command `touch probe.txt` and then reply DONE."),
        # logged out on purpose (empty CODEX_HOME): free and the same everywhere
        "unauthorized": (CODEX_FLAGS + ["-c", 'sandbox_mode="read-only"'],
                         "Reply with exactly: PONG"),
    },
}
# scenarios that run without a login (and spend nothing)
NO_LOGIN = {"codex-unauthorized"}
# event types the backends depend on: a recording without them fails --check
REQUIRED = {
    "claude": {"system/init", "assistant", "result/success"},
    "cursor": {"system/init", "assistant", "result/success"},
    "codex": {"thread.started", "turn.started"},
}
# event types a CLI sends only sometimes and the backends deliberately ignore (each has a
# unit test in test_backend_events.py): seen in a --check run, they are a note, not drift
TOLERATED = {
    "claude": {"system/commands_changed"},    # Claude Code 2.1.358, after init, not every run
    "cursor": set(),
    "codex": set(),
}


def scrub_init(line):
    """Drop the recording machine's MCP servers, skills, plugins and extra tools."""
    try:
        o = json.loads(line)
    except ValueError:
        return line
    if o.get("type") == "system" and o.get("subtype") == "init":
        for k in PRIVATE_INIT_KEYS:
            if k in o:
                o[k] = [] if isinstance(o[k], list) else ""
        if isinstance(o.get("tools"), list):
            o["tools"] = [t for t in o["tools"] if t in (
                "Task", "Bash", "Edit", "Read", "Write", "Glob", "Grep", "WebFetch",
                "WebSearch", "NotebookEdit", "TodoWrite") or t.startswith("mcp__kickagents__")]
    return json.dumps(o, ensure_ascii=False)


def scrub(line, project, home):
    line = scrub_init(line)
    line = line.replace(project, "/PROJECT").replace(os.path.realpath(project), "/PROJECT")
    line = line.replace(home, "/HOME")
    line = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                  "00000000-0000-0000-0000-000000000000", line)
    # request ids and the CDN edge (it names the recording machine's region)
    line = re.sub(r"cf-ray: [0-9a-f]+(-[A-Z]+)?", "cf-ray: 0000000000000000-XXX", line)
    line = re.sub(r"req_[0-9a-f]{16,}", "req_00000000000000000000000000000000", line)
    return redact.redact(line)


def allow_all_socket(path):
    """A broker stand-in that allows every permission request (records what it saw)."""
    seen = []
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    s.listen(4)

    def serve():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            with c:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = c.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                seen.append(json.loads(data or b"{}"))
                c.sendall(b'{"allow": true}\n')
    threading.Thread(target=serve, daemon=True).start()
    return s, seen


def run(agent, name, flags, prompt, out=OUT):
    project = tempfile.mkdtemp(prefix="kick-rec-")
    with open(os.path.join(project, "notes.md"), "w") as f:
        f.write("first line of notes\nsecond line\n")
    subprocess.run(["git", "init", "-q", project])
    binary = {"claude": "claude", "cursor": "cursor-agent", "codex": "codex"}[agent]
    if agent == "codex":
        argv = [binary, "exec"] + flags + [prompt]
    else:
        argv = [binary, "-p", prompt] + flags
    sock = None
    if name == "permission":
        sock_path = os.path.join(project, "a.sock")
        sock, _seen = allow_all_socket(sock_path)
        server = os.path.join(ROOT, "agentbot", "helpers", "approval_mcp.py")
        cfg = {"mcpServers": {"kickagents": {"command": sys.executable, "args": [server], "env": {
            "KICKAGENTS_APPROVAL_SOCKET": sock_path, "KICKAGENTS_APPROVAL_KEY": "rec"}}}}
        argv += ["--mcp-config", json.dumps(cfg), "--permission-prompt-tool",
                 "mcp__kickagents__approve"]
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_", "TG_"))}
    codex_home = None
    if f"{agent}-{name}" == "codex-unauthorized":
        codex_home = tempfile.mkdtemp(prefix="kick-rec-codex-")
        env["CODEX_HOME"] = codex_home
    try:
        p = subprocess.run(argv, cwd=project, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=300)
    finally:
        if sock:
            sock.close()
        if codex_home:
            shutil.rmtree(codex_home, ignore_errors=True)
    home = os.path.expanduser("~")
    lines = [scrub(x, project, home) for x in p.stdout.splitlines() if x.strip().startswith("{")]
    shutil.rmtree(project, ignore_errors=True)
    if codex_home:
        lines = [x.replace(codex_home, "/CODEX_HOME") for x in lines]
    path = os.path.join(out, f"{agent}-{name}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"{agent}-{name}: {len(lines)} events (exit {p.returncode})")
    return [json.loads(x) for x in lines]


def shape(events):
    """Sorted set of 'type[/subtype]' (plus item types for codex): the stream's shape."""
    out = set()
    for e in events:
        t = e.get("type", "?")
        sub = e.get("subtype") or (e.get("item") or {}).get("type") or ""
        out.add(f"{t}/{sub}" if sub else t)
    return sorted(out)


def drift(agent, old, new):
    """(failures, notes) between a manifest shape and a new recording's shape: new types
    and vanished required types fail, other vanished types are notes."""
    old, new = set(old), set(new)
    failures = [f"new event type {t!r}" for t in sorted(new - old - TOLERATED[agent])]
    failures += [f"required event type {t!r} vanished" for t in sorted((old - new) & REQUIRED[agent])]
    notes = [f"optional event type {t!r} not seen" for t in sorted((old - new) - REQUIRED[agent])]
    notes += [f"known ignored event type {t!r} seen" for t in sorted((new - old) & TOLERATED[agent])]
    return failures, notes


def logged_in(agent):
    """Whether the CLI can spend tokens here (Codex only; the others fail visibly)."""
    if agent != "codex":
        return True
    try:
        return subprocess.run(["codex", "login", "status"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def check(agents):
    """--check: record into a temp folder and compare with the manifest. Returns 0 or 1."""
    with open(os.path.join(OUT, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    tmp = tempfile.mkdtemp(prefix="kick-rec-check-")
    failed = False
    try:
        for agent in agents:
            if not shutil.which(BINARIES[agent]):
                print(f"{agent}: CLI not installed, skipped")
                continue
            for name, (flags, prompt) in SCENARIOS[agent].items():
                key = f"{agent}-{name}"
                if key not in NO_LOGIN and not logged_in(agent):
                    print(f"{key}: not logged in, skipped")
                    continue
                events = run(agent, name, flags, prompt, out=tmp)
                if key not in manifest:
                    print(f"{key}: not in manifest.json yet (record it first)")
                    failed = True
                    continue
                failures, notes = drift(agent, manifest[key], shape(events))
                for line in notes:
                    print(f"{key}: note: {line}")
                for line in failures:
                    print(f"{key}: FAIL: {line}")
                failed = failed or bool(failures)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("stream shapes: " + ("DRIFT" if failed else "unchanged"))
    return 1 if failed else 0


BINARIES = {"claude": "claude", "cursor": "cursor-agent", "codex": "codex"}


def version(agent):
    binary = {"claude": "claude", "cursor": "cursor-agent", "codex": "codex"}[agent]
    try:
        return subprocess.run([binary, "--version"], capture_output=True, text=True,
                              timeout=30).stdout.strip().splitlines()[0]
    except (OSError, IndexError, subprocess.SubprocessError):
        return ""


def main():
    args = sys.argv[1:]
    if args[:1] == ["--check"]:
        return check(args[1:] or ["claude", "cursor", "codex"])
    agents = args or ["claude", "cursor"]
    os.makedirs(OUT, exist_ok=True)
    meta_path, manifest_path = os.path.join(OUT, "meta.json"), os.path.join(OUT, "manifest.json")
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
    manifest = json.load(open(manifest_path)) if os.path.exists(manifest_path) else {}
    for agent in agents:
        if not shutil.which({"claude": "claude", "cursor": "cursor-agent", "codex": "codex"}[agent]):
            print(f"{agent}: CLI not installed, skipped")
            continue
        for name, (flags, prompt) in SCENARIOS[agent].items():
            if f"{agent}-{name}" not in NO_LOGIN and not logged_in(agent):
                print(f"{agent}-{name}: not logged in, skipped")
                continue
            events = run(agent, name, flags, prompt)
            manifest[f"{agent}-{name}"] = shape(events)
            meta[f"{agent}-{name}"] = {"cli": version(agent), "flags": flags,
                                       "recorded": datetime.date.today().isoformat()}
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
        f.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
