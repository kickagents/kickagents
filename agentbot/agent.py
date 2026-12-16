"""Generic streaming runner shared by all backends.

Owns process management, the stderr-drain thread, timeout + inactivity watchdogs,
anti-flood output batching, and final-answer/footer delivery. Everything
agent-specific is delegated to the Backend (argv + event parsing + footer).

`Runner` is the free edition: after the answer it waits for background tasks to
finish (the chat stays busy; the watchdog keeps the user informed; /cancel stops).
The closed Pro package subclasses it to detach instead (see the override points).
"""

import collections
import json
import os
import signal
import subprocess
import sys
import threading
import time

from . import approvals, config, navigation, outputs, progress
from .telegram import send_quiet
from .backends import Sink, is_auth_error, is_limit_answer, is_limit_text

IDLE_WARN_SEC = 120        # first heartbeat after this much silence (then backs off)
HELD_TEXT_SEC = 3          # card mode: the agent spoke, then went quiet: show its words
CLI_LAUNCH_RETRY_SEC = 1.5  # a self-updating CLI can vanish for a moment mid-swap


def _descendants(pid):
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


def kill_tree(pid, sig=signal.SIGKILL):
    """Stop an agent and everything it started. The agent runs in its own process group,
    but an agent may put a background command in a group of its own (Claude's
    `run_in_background` does), which a plain killpg missed: `sleep 60` kept running after
    Stop. The tree is read before anything is killed, while the parent links still exist.
    The bot's own group is never signalled."""
    tree = _descendants(pid)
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


def _reap(p, term, kill):
    """Reap the finished CLI. After the final result it should exit on its own;
    a background child it spawned may still hold the pipe, but that no longer
    blocks us (we already delivered the answer before calling this). Give it room
    to exit cleanly, then SIGTERM the group so the CLI can finalize its session
    file, and only SIGKILL if it ignores that. Returns True if it had to be
    signalled (i.e. a lingering process was stopped)."""
    def close_pipes():
        for pipe in (p.stdout, p.stderr):
            try:
                if pipe:
                    pipe.close()
            except (OSError, AttributeError):
                pass

    try:
        p.wait(timeout=6)                    # healthy CLI exits within ~1s of result
        close_pipes()
        return False
    except subprocess.TimeoutExpired:
        pass
    term()                                   # graceful: lets it finalize its session
    try:
        p.wait(timeout=4)
        close_pipes()
        return True
    except subprocess.TimeoutExpired:
        pass
    kill()                                   # last resort
    try:
        p.wait(timeout=4)
    except subprocess.TimeoutExpired:
        pass
    close_pipes()
    return True


def _send_new_files(tg, cfg, chat_id, cwd, before, touched, since, requested=()):
    """Attach the files the agent asked for (`[[send: path]]`) and the ones it
    created this turn, up to outputs.MAX_SEND."""
    send = getattr(tg, "send_document", None)
    if send is None:
        return
    files = []
    for path in requested:
        if os.path.isfile(path) and navigation.is_allowed_path(cfg, path):
            files.append(path)
        else:
            tg.send(chat_id, f"❌ Can't send {path}: not a file or not allowed.")
    exclude = (config.upload_dir(),                                  # user uploads
               cfg.log_path, cfg.log_path + ".state.json")
    try:
        files += [p for p in outputs.new_files(cwd, before, touched, since, exclude)
                  if p not in files]
    except Exception as e:  # noqa: BLE001 - never fail a turn over this
        print(f"[warn] new-file scan: {e}", file=sys.stderr)
    if not files:
        return

    base = os.path.realpath(cwd) if cwd else ""     # files come back realpath'd

    def label(path):
        rel = os.path.relpath(path, base) if base else path
        return path if rel.startswith("..") else rel
    for path in files[:outputs.MAX_SEND]:
        try:
            too_big = os.path.getsize(path) > outputs.MAX_BYTES
        except OSError:                               # deleted or moved since the scan
            continue
        if too_big:
            tg.send(chat_id, f"📦 {label(path)} is over 50 MB, too big for Telegram. It's at:\n{path}")
        elif not send(chat_id, path, f"📎 {label(path)}"):
            tg.send(chat_id, f"❌ Couldn't send {label(path)} - it's at:\n{path}")
    rest = files[outputs.MAX_SEND:]
    if rest:
        tg.send(chat_id, f"📦 {len(rest)} more new file(s) not attached:\n"
                         + "\n".join(label(p) for p in rest[:20])
                         + ("\n…" if len(rest) > 20 else ""))


class Runner:
    """One agent turn. Override points (all no-ops / waits in the free edition):
    `wait_background`, `footer_lines`, `intercept_emit`, `is_detached`, `mark_detached`,
    `cleanup_detached`, `detach`."""

    def __init__(self, tg, cfg, backend, prompt, cwd, session, chat_id, st):
        self.tg, self.cfg, self.backend = tg, cfg, backend
        self.prompt, self.cwd, self.session = prompt, cwd, session
        self.chat_id, self.st = chat_id, st
        self.p = None
        self.err_lines = collections.deque(maxlen=400)   # stderr tail; a chatty CLI can't grow it
        self.fg_done = threading.Event()        # first result seen (answer ready)
        self.reader_done = threading.Event()    # stdout reached EOF (process done emitting)
        self.reap_lock = threading.Lock()       # serialize the finished-vs-detach decision
        self.stop_watch = threading.Event()
        self.t0 = time.monotonic()
        self.buf, self.last_flush = [], time.monotonic()
        self.buf_lock = threading.RLock()       # reader thread emits, watchdog flushes stale lines
        self.last_out = time.monotonic()
        self.last_action = ""                   # most recent progress line
        self.sink = Sink(self.emit)
        self.sink.session = session
        self.held = []                          # the agent's latest words, not sent yet
        self.held_at = 0.0
        self.said = ""                          # the agent's words already sent (card mode)
        self.card = None                        # progress card (one edited message per run)
        if getattr(cfg, "progress", "card") == "card" and hasattr(tg, "send_card"):
            label = getattr(backend, "label", "") or backend.name.capitalize()
            where = os.path.basename(os.path.normpath(cwd)) if cwd else ""
            self.card = progress.ProgressCard(
                tg, chat_id, f"{label} · {where}" if where else label,
                f"r:stop:{getattr(st, 'gen', 0)}", cfg.stream_flush_sec or 2.5)

    # -- override points (free edition behaviour) --
    def wait_background(self):
        """Called once the foreground answer is in. Return when the turn may end.
        Free edition: wait for the stream to end, i.e. every background task
        finished (or /cancel killed the process group)."""
        self.reader_done.wait()

    def footer_lines(self):
        """Free edition: the short footer (model and effort). Pro adds context and limits."""
        return self.backend.footer_basic(self.sink, self.st, self.cfg)

    def intercept_emit(self, line):
        """Return True to take over a progress line (Pro: push it after detaching)."""
        return False

    def is_detached(self):
        return False

    def mark_detached(self):
        """Called under reap_lock when the stream is still open at the end of the turn."""

    def cleanup_detached(self):
        """Called by the reader thread at EOF when the turn had detached."""

    def detach(self):
        """Stream still open at the end of the turn. Free edition never gets here
        (it waits for EOF); stop the leftover process to be safe."""
        _reap(self.p, self.term, self.killpg)

    def offer_blocked(self, blocked):
        """Cursor and Codex cannot ask while they run: they skip what is not allowed. Show
        the owner what was skipped, with a button to allow it and continue the session."""
        label = getattr(self.backend, "label", "") or self.backend.name.capitalize()
        seen = []
        for what in blocked:
            if what not in seen:
                seen.append(what)
        items = "\n".join(f"• {w[:300]}" for w in seen[:8])
        more = f"\n• … and {len(seen) - 8} more" if len(seen) > 8 else ""
        gen = getattr(self.st, "gen", 0)
        markup = {"inline_keyboard": [[
            {"text": "✅ Allow and continue", "callback_data": f"ab:{gen}:y"},
            {"text": "❌ Skip", "callback_data": f"ab:{gen}:n"}]]}
        text = (f"🔐 {label} was not allowed to:\n{items}{more}\n\n"
                f"Allow and continue: the next step of {label} runs with these actions "
                "allowed (for that one run).")
        self.st.blocked_actions = seen
        send = getattr(self.tg, "send_markup", None)
        if send is not None:
            send(self.chat_id, text, markup)

    # -- process helpers --
    def killpg(self, sig=signal.SIGKILL):
        if self.p is not None:
            kill_tree(self.p.pid, sig)

    def term(self):
        self.killpg(signal.SIGTERM)

    # -- streaming --
    def flush(self):
        with self.buf_lock:                     # held while sending: keeps message order
            if not self.buf:
                return
            text = "\n".join(self.buf).strip()
            lines = list(self.buf)
            self.buf.clear()
            self.last_flush = time.monotonic()
            if self.card is not None:
                for line in lines:
                    if progress.is_agent_text(line):
                        self.hold_text(line)
                    elif line.strip():
                        self.release_text(resume=False)
                        self.card.add(line)
                self.card.update()
            elif text:
                self.tg.send(self.chat_id, text)

    def hold_text(self, line):
        """Card mode: the agent spoke. Close the current card and keep the words until the
        next step (then they go out silently) or the end of the run (then they are the
        answer, and that message notifies)."""
        if not self.held:
            self.card.split()
            self.held_at = time.monotonic()
        self.held.append(line.strip("\n"))

    def release_text(self, silent=True, resume=True):
        """Send the held words as one formatted message (then, unless a step follows at
        once, a fresh card with the time and Stop below them)."""
        if not self.held:
            return ""
        text = "\n\n".join(t for t in self.held if t.strip())
        self.held = []
        if text.strip():
            self.send_words(outputs.strip_send_markers(text), silent=silent)
            self.said += "\n" + text
        if self.card is not None:
            self.card.holding = False
            if resume and not self.st.cancelled:
                self.card.resume()                   # time and Stop again, below the words
        return text

    def send_words(self, text, silent=False):
        """Send the agent's words; the first part goes into the empty progress card when
        there is one (it was on screen, it must not vanish). True if it did: an edit makes
        no sound, so the caller notifies another way."""
        spare = self.card.take_spare() if self.card is not None else None
        if spare is not None:
            try:
                return bool(self.tg.send(self.chat_id, text, silent=silent, into=spare))
            except TypeError:                     # a transport without `into`
                delete = getattr(self.tg, "delete_message", None)
                if delete is not None:
                    delete(self.chat_id, spare)
        if silent:
            self.tg.send(self.chat_id, text, silent=True)
        else:
            self.tg.send(self.chat_id, text)
        return False

    def said_already(self, text):
        """True if `text` already went out as the agent's words (card mode)."""
        text = outputs.strip_send_markers(text)
        return not text.strip() or "".join(text.split()) in "".join(
            outputs.strip_send_markers(self.said).split())

    def flush_stale(self):
        """Send buffered lines older than the flush interval. Without this a line printed
        right before a long silent step (a build, a long command) stayed hidden until the
        next event or the idle notice."""
        with self.buf_lock:
            if self.buf and time.monotonic() - self.last_flush >= self.cfg.stream_flush_sec:
                self.flush()

    def emit(self, line):
        line = outputs.strip_send_markers(line)   # files go out after the answer
        if self.intercept_emit(line):
            return
        self.last_out = time.monotonic()
        if line.strip():
            self.last_action = line.strip()
        with self.buf_lock:
            self.buf.append(line)
            if sum(len(x) + 1 for x in self.buf) > 1500 or \
               (time.monotonic() - self.last_flush) > self.cfg.stream_flush_sec:
                self.flush()

    def watch(self):
        """Inactivity watchdog: while the agent is quiet (e.g. waiting on a long
        command / tool), keep the user informed with elapsed time and the last
        step. Never kills. Also sends buffered lines once they are older than the
        flush interval, so the last thing the agent said is never stuck."""
        p = self.p
        interval = IDLE_WARN_SEC          # grows each nudge; resets when output resumes
        last_notice = 0.0
        tick = max(0.2, min(20.0, float(self.cfg.stream_flush_sec or 20.0)))
        while not self.stop_watch.wait(tick):
            if not self.st.cancelled:
                self.flush_stale()
            if p.poll() is not None or self.st.cancelled:
                if p.poll() is not None:
                    return
                continue
            now = time.monotonic()
            if self.card is not None:                    # the card shows the elapsed time
                with self.buf_lock:                      # words, then a long silent think
                    if self.held and now - self.held_at >= HELD_TEXT_SEC:
                        self.release_text()
                if self.card.dirty or now - self.card.last_edit >= 10:
                    self.card.update()
                continue
            if now - self.last_out < IDLE_WARN_SEC:      # producing output -> quiet, reset
                interval = IDLE_WARN_SEC
                continue
            if now - last_notice < interval:             # not time for the next nudge yet
                continue
            self.flush()
            elapsed = int(now - self.t0)
            mins = f"{elapsed // 60}m {elapsed % 60}s" if elapsed >= 60 else f"{elapsed}s"
            step = self.last_action.strip()
            step = "working" if (not step or step[0] in "💭✍️") else step.splitlines()[0][:80]
            desc = f"running: {step}" if step != "working" else "working"
            self.tg.send(self.chat_id, f"⏳ still {desc} · ~{mins} elapsed. /cancel to stop")
            last_notice = now
            interval = min(interval * 2, 1800)           # back off (cap 30m) to avoid spam

    def reader(self):
        """Read the whole stream. A backend that manages background tasks natively
        (Claude) keeps the process alive past the first result to deliver the
        task-completion callback + its follow-up turn, so we read to EOF instead
        of breaking. A leftover child that merely holds the pipe (no native bg
        signal) would never EOF, so there we stop at the first result."""
        sink = self.sink
        try:
            for raw in self.p.stdout:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    o = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                self.backend.handle_event(o, sink)
                if sink.result:
                    self.fg_done.set()
                    if not sink.bg_seen:
                        break
        finally:
            self.fg_done.set()
            with self.reap_lock:           # atomic vs the end-of-turn detach decision
                self.reader_done.set()
                owned = self.is_detached()
            if owned:                      # the turn already ended; own the cleanup
                self.cleanup_detached()

    def shown(self, text):
        """Already in the chat: streamed (messages mode) or sent as the agent's words."""
        if self.card is not None:
            return self.said_already(text)
        return self.already_shown(text)

    def already_shown(self, text):
        """True if `text` was already streamed live (so we don't re-send it)."""
        text = outputs.strip_send_markers(text)
        return not text.strip() or "".join(text.split()) in "".join(
            outputs.strip_send_markers(self.sink.partial).split())

    # -- the turn --
    def run(self):
        """Run the agent and stream to the chat. Returns (new_session_id, error|None).
        Claude's permission prompts go to the owner in Telegram while the run is live."""
        broker = approvals.BROKER
        self.approval_key = None
        live = getattr(self.backend, "live_approvals", None)
        if broker is not None and getattr(self.cfg, "approvals", False) and \
                (self.backend.name == "claude" or (callable(live) and live(self.cfg))):
            label = getattr(self.backend, "label", "") or self.backend.name.capitalize()
            self.approval_key = broker.register(self.chat_id, self.cwd, label, self.card)
        try:
            return self._run()
        finally:
            if self.approval_key:
                broker.unregister(self.approval_key)

    def _run(self):
        tg, cfg, backend, st, chat_id = self.tg, self.cfg, self.backend, self.st, self.chat_id
        cwd, session, prompt = self.cwd, self.session, self.prompt
        send_files = getattr(cfg, "send_generated_files", False)
        if send_files:
            prompt += outputs.SEND_HINT          # teach the agent the [[send: path]] marker
        argv = backend.build_argv(cfg, prompt, cwd, session, st)
        st.allow_all_once = False                # one run only, consumed by build_argv
        if self.approval_key:
            if backend.name == "claude":
                argv += approvals.BROKER.claude_argv(self.approval_key)
            else:                                 # Cursor over ACP: the bridge asks the bot
                argv = backend.approval_argv(argv, approvals.BROKER.path, self.approval_key)
        if self.card is not None:
            self.card.update(force=True)         # the card appears as soon as the run starts
        started_at = time.time()
        before = outputs.snapshot(cwd) if send_files else set()
        for attempt in range(2):
            try:
                self.p = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, text=True,
                                          start_new_session=True, bufsize=1)
                break
            except FileNotFoundError:
                if attempt == 0:               # CLI may be briefly gone mid auto-update
                    time.sleep(CLI_LAUNCH_RETRY_SEC)
                    continue
                return session, (
                    f"⚠️ '{backend.name}' CLI not found ({argv[0]}). It may be updating - "
                    f"resend in a moment, or set its full path in secrets.env "
                    f"(TG_AGENT_{backend.name.upper()}_BIN).")
        p = self.p
        st.proc = p
        if st.cancelled:                       # /cancel arrived while the CLI was starting
            self.killpg()
        err_lines = self.err_lines
        threading.Thread(target=lambda: err_lines.extend(p.stderr) if p.stderr else None,
                         daemon=True).start()

        hard_timer = None
        if cfg.timeout_sec > 0:
            hard_timer = threading.Timer(cfg.timeout_sec, self.killpg)
            hard_timer.daemon = True
            hard_timer.start()

        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.reader, daemon=True).start()

        self.fg_done.wait()
        self.wait_background()

        self.stop_watch.set()
        if hard_timer:
            hard_timer.cancel()
        self.flush()
        sink = self.sink
        held = ""
        if self.card is not None:
            with self.buf_lock:
                held, self.held = "\n\n".join(t for t in self.held if t.strip()), []
            self.card.finish("stopped" if st.cancelled else
                             "done" if sink.result and not sink.err else "failed")
        quiet_answer = False                     # the answer went out silently earlier

        if not sink.result:
            if st.cancelled:
                outcome = (sink.session, None)
            else:
                if held.strip():
                    self.send_words(outputs.strip_send_markers(held))
                    self.said += "\n" + held
                salvage = (sink.answer or sink.partial).strip()
                if salvage:
                    if not self.shown(salvage):
                        tg.send(chat_id, outputs.strip_send_markers(salvage))
                    tg.send(chat_id, "⚠️ (turn may be incomplete)")
                    outcome = (sink.session, None)
                elif sink.err and is_auth_error(sink.err):
                    # the "not logged in" notice (with Log in in Pro) follows: the raw
                    # HTTP 401 text in front of it was noise
                    outcome = (sink.session, None)
                elif sink.err:
                    outcome = (sink.session, f"⚠️ {backend.name} error: {sink.err}")
                else:
                    tail = "".join(err_lines)[-800:]
                    outcome = (sink.session,
                               f"⚠️ Request interrupted (no final answer).\n{tail}")
        else:
            answer = (sink.answer or "").strip()
            if held.strip():                     # the agent's last words: notify with them
                answered = not answer or "".join(answer.split()) in "".join(held.split())
                if self.send_words(outputs.strip_send_markers(held), silent=not answered) \
                        and answered:
                    quiet_answer = True          # written into the card: the footer notifies
                self.said += "\n" + held
            if answer and not self.shown(answer):
                if self.send_words(outputs.strip_send_markers(answer)):
                    quiet_answer = True
            elif answer and self.card is not None and not held.strip():
                quiet_answer = True              # sent silently while the agent thought
            try:
                foot = self.footer_lines()
            except Exception as e:  # noqa: BLE001 - a footer must never turn an answer into an error
                print(f"[warn] footer: {e}", file=sys.stderr)
                foot = None
            if foot:
                if quiet_answer:                 # one sound when the turn is over
                    tg.send(chat_id, "\n".join(foot))
                else:
                    send_quiet(tg, chat_id, "\n".join(foot))
            outcome = (sink.session, None)
        if self.card is not None:
            self.card.close_spare("✅" if sink.result else "🛑" if st.cancelled else "⚠️")

        # Decide atomically whether the turn finished or the stream is still open,
        # so we never both reap here and in the reader thread's finally.
        with self.reap_lock:
            finished = self.reader_done.is_set()
            if not finished:
                self.mark_detached()

        if finished:
            # everything - including any background callback - finished within the turn.
            # A leftover child that merely held the pipe (no native bg protocol) is
            # stopped by _reap; say so.
            if _reap(p, self.term, self.killpg):
                tg.send(chat_id, "🧹 A background task was left running and has been "
                                 "stopped - it can't continue after the turn ends.")
        else:
            self.detach()

        if sink.blocked and not st.cancelled:
            self.offer_blocked(sink.blocked)

        if send_files and not st.cancelled:
            requested = outputs.send_requests(sink.partial + "\n" + (sink.answer or ""), cwd)
            _send_new_files(tg, cfg, chat_id, cwd, before, sink.touched, started_at, requested)

        # Flag a usage/rate-limit block so the app can react (Pro: auto-continue at reset).
        # The agent's answer only counts when the turn failed: a normal answer about
        # HTTP 401 or rate limiting once gave a false "not logged in" (live E2E). The
        # error channels (stderr, the CLI's error) count always.
        result = sink.result if isinstance(sink.result, dict) else {}
        failed = not sink.result or bool(result.get("is_error"))
        blocked_text = " ".join(filter(None, [
            sink.answer if failed else "", sink.err, outcome[1],
            "".join(err_lines)[-1500:]]))
        if is_limit_text(blocked_text) or is_limit_answer(sink.answer):
            st.limit_hit = True
            st.limit_reset_epoch = backend.limit_reset_epoch(cfg)
        else:
            st.limit_hit = False
            st.limit_reset_epoch = 0.0
        # a CLI that refused for lack of auth: the app reacts (Pro: one-tap re-login)
        st.auth_failed = bool(blocked_text) and is_auth_error(blocked_text)
        return outcome


def run_stream(tg, cfg, backend, prompt, cwd, session, chat_id, st, runner_cls=None):
    """Run one turn with `runner_cls` (default: the free-edition Runner)."""
    cls = runner_cls or Runner
    return cls(tg, cfg, backend, prompt, cwd, session, chat_id, st).run()
