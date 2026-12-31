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
import logging
import os
import secrets
import subprocess
import threading
import time

from . import approvals, config, navigation, oscompat, outputs, progress, secretfiles, secretsend
from .backends import Sink, is_auth_error, is_limit_answer, is_limit_text
from .backends.base import add_options
from .telegram import send_quiet

logger = logging.getLogger(__name__)

IDLE_WARN_SEC = 120        # first heartbeat after this much silence (then backs off)
HELD_TEXT_SEC = 3          # card mode: the agent spoke, then went quiet: show its words
CLI_LAUNCH_RETRY_SEC = 1.5  # a self-updating CLI can vanish for a moment mid-swap


# kept here for callers and tests that use agent.kill_tree / agent._descendants
_descendants = oscompat.descendants
kill_tree = oscompat.kill_tree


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


def _send_new_files(tg, cfg, chat_id, cwd, before, touched, since, requested=(),
                    existed=()):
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
        files += [p for p in outputs.new_files(cwd, before, touched, since, exclude, existed)
                  if p not in files]
    except Exception as e:  # never fail a turn over this
        logger.warning("new-file scan: %s", e, exc_info=True)
    if not files:
        return

    base = os.path.realpath(cwd) if cwd else ""     # files come back realpath'd
    mask = getattr(cfg, "redact_secrets", True)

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
        elif mask and secretfiles.is_secret_file(path):     # masked + Send unmasked button
            secretsend.send_secret(tg, send, chat_id, path, label(path),
                                   created=path not in requested)
        elif not send(chat_id, path, f"📎 {label(path)}"):
            tg.send(chat_id, f"❌ Couldn't send {label(path)} - it's at:\n{path}")
    rest = files[outputs.MAX_SEND:]
    if rest:
        tg.send(chat_id, f"📦 {len(rest)} more new file(s) not attached:\n"
                         + "\n".join(label(p) for p in rest[:20])
                         + ("\n…" if len(rest) > 20 else ""))


def fit_command_line(backend, argv, prompt):
    """(argv ready for Popen, text for its stdin or None, error text or None).

    argv goes through oscompat.resolve_argv. Windows only: CreateProcess refuses a command
    line over 32767 characters, and the prompt (TG_AGENT_MAX_PROMPT_LEN, 32000 by default,
    plus the bot's notes) can be longer. Then the prompt goes to stdin when the CLI can
    read it there (backend.stdin_argv), else the owner gets a clear message instead of
    "CLI not found". On macOS and Linux nothing changes: argv as is, no stdin."""
    resolved = oscompat.resolve_argv(argv)
    n = oscompat.cmdline_too_long(resolved)
    if not n:
        return resolved, None, None
    alt = backend.stdin_argv(list(argv), prompt)
    if alt is not None:
        moved = oscompat.resolve_argv(alt)
        if not oscompat.cmdline_too_long(moved):
            return moved, prompt, None
    label = getattr(backend, "label", "") or backend.name
    return None, None, (
        f"⚠️ This message is too long for Windows: the {label} command line would be {n} "
        f"characters, the limit is {oscompat.CMDLINE_LIMIT}. Send a shorter message, or "
        f"save the text to a file in the project and ask the agent to read it.")


def feed_stdin(p, text):
    """Write the prompt to the agent's stdin as UTF-8 (bytes: text mode would turn every
    newline into CRLF on Windows), then close it so the CLI sees the end."""
    try:
        p.stdin.buffer.write(text.encode("utf-8"))
        p.stdin.buffer.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            p.stdin.close()
        except (OSError, ValueError):
            pass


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
        self.sink.cwd = cwd or ""
        self.held = []                          # the agent's latest words, not sent yet
        self.held_at = 0.0
        self.said = ""                          # the agent's words already sent (card mode)
        self.card = None                        # progress card (one edited message per run)
        self.hard_timer = None                  # TG_AGENT_TIMEOUT_SEC: kills the run
        self.bad_events = 0                     # stream events the backend could not read
        # the Stop button acts on this run only: a card from an earlier run or from before
        # a restart carries another token
        self.stop_token = secrets.token_hex(6)
        try:
            st.run_token = self.stop_token
        except AttributeError:
            pass
        if getattr(cfg, "progress", "card") == "card" and hasattr(tg, "send_card"):
            label = getattr(backend, "label", "") or backend.name.capitalize()
            where = os.path.basename(os.path.normpath(cwd)) if cwd else ""
            self.card = progress.ProgressCard(
                tg, chat_id, f"{label} · {where}" if where else label,
                f"r:stop:{self.stop_token}", cfg.stream_flush_sec or 2.5)
            self.card.on_live = lambda mid: self.journal(card=mid)

    def journal(self, **fields):
        """Tell the restart journal (persist.py) the live card or the agent's pid, so a
        bot restart mid-run can name the run and remove its dead Stop button."""
        note = getattr(self.st, "journal", None)
        if callable(note):
            try:
                note(**fields)
            except Exception as e:  # never fail a run over this
                logger.warning("run journal: %s", e, exc_info=True)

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
        # `<gen>.<random>`: the offer expires with a context change (gen) and never matches
        # a button from an earlier offer or from before a restart (random)
        key = f"{getattr(self.st, 'gen', 0)}.{secrets.token_hex(6)}"
        markup = {"inline_keyboard": [[
            {"text": "✅ Allow and continue", "callback_data": f"ab:{key}:y"},
            {"text": "❌ Skip", "callback_data": f"ab:{key}:n"}]]}
        text = (f"🔐 {label} was not allowed to:\n{items}{more}\n\n"
                f"Allow and continue: the next step of {label} runs with these actions "
                "allowed (for that one run).")
        self.st.blocked_actions = seen
        self.st.blocked_key = key
        send = getattr(self.tg, "send_markup", None)
        if send is not None:
            send(self.chat_id, text, markup)

    # -- process helpers --
    def killpg(self, sig=oscompat.SIGKILL):
        if self.p is not None:
            kill_tree(self.p.pid, sig)

    def term(self):
        self.killpg(oscompat.SIGTERM)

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
            used = bool(self.tg.send(self.chat_id, text, silent=silent, into=spare))
            if not used:
                self.card.orphan(spare)          # it still shows Stop: closed at the end
            return used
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
        self.sink.event("line", text=line)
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
                if not isinstance(o, dict):        # a stray JSON value, not an event
                    continue
                try:
                    self.backend.handle_event(o, sink)
                except Exception:  # one odd event must not lose the answer
                    # the CLIs change their stream format now and then: skip the event, keep
                    # reading; the traceback once per run, then only a count at the end
                    self.bad_events += 1
                    if self.bad_events == 1:
                        logger.exception("bad %s event skipped: %.200s", self.backend.name, raw)
                    continue
                if sink.result:
                    self.fg_done.set()
                    if not sink.bg_seen:
                        break
        finally:
            if self.bad_events > 1:
                logger.warning("%d %s events of this run could not be read and were skipped",
                               self.bad_events, self.backend.name)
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

    def launch(self, argv, prompt):
        """Start the CLI into self.p. Returns (argv, stdin text or None, error text or
        None); on an error nothing runs."""
        backend, cwd = self.backend, self.cwd
        hint = f"TG_AGENT_{backend.name.upper()}_BIN"
        try:
            argv, stdin_text, too_long = fit_command_line(backend, argv, prompt)
        except ValueError as e:                 # Windows: a batch file we will not run
            return argv, None, f"⚠️ {e} ({hint} in secrets.env)."
        if too_long:
            return argv, None, too_long
        extra = {} if stdin_text is None else {"stdin": subprocess.PIPE}
        for attempt in range(2):
            try:
                self.p = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, text=True,
                                          encoding="utf-8", errors="replace",
                                          bufsize=1, **extra, **oscompat.popen_kwargs())
                return argv, stdin_text, None
            except FileNotFoundError:
                if attempt == 0:               # CLI may be briefly gone mid auto-update
                    time.sleep(CLI_LAUNCH_RETRY_SEC)
                    continue
                return argv, None, (
                    f"⚠️ '{backend.name}' CLI not found ({argv[0]}). It may be updating - "
                    f"resend in a moment, or set its full path in secrets.env ({hint}).")
            except OSError as e:               # not executable, WinError 193, ...
                return argv, None, (
                    f"⚠️ Couldn't start the '{backend.name}' CLI ({argv[0]}): {e}. Check "
                    f"that it runs in a terminal, or set its full path in secrets.env "
                    f"({hint}).")
        return argv, None, f"⚠️ '{backend.name}' CLI not found ({argv[0]})."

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
        self.sink.event("start", backend=self.backend.name, cwd=self.cwd or "", prompt=self.prompt)
        outcome = (self.session, "the run failed")    # what `end` says if _run raises
        try:
            outcome = self._run()
            return outcome
        finally:
            if self.approval_key:
                broker.unregister(self.approval_key)
            self.sink.event("end", session=outcome[0], error=outcome[1],
                            answer=self.sink.answer or "", cancelled=bool(self.st.cancelled))

    def _run(self):
        """One turn: start the CLI, wait for the answer (and, in the free edition, for its
        background tasks), deliver it, end the process, then attach files and classify a
        usage-limit or login failure for the app."""
        send_files = bool(getattr(self.cfg, "send_generated_files", False))
        argv, prompt = self._command(send_files)
        started_at = time.time()
        before = outputs.snapshot(self.cwd) if send_files else set()
        err = self._start(argv, prompt)
        if err is not None:
            return self.session, err

        self.fg_done.wait()
        self.wait_background()
        self.stop_watch.set()
        if self.hard_timer:
            self.hard_timer.cancel()
        self.flush()

        outcome = self._deliver_answer()
        self._finish_process()
        sink, st = self.sink, self.st
        if sink.blocked and not st.cancelled:
            self.offer_blocked(sink.blocked)
        if send_files and not st.cancelled:
            requested = outputs.send_requests(sink.partial + "\n" + (sink.answer or ""), self.cwd)
            _send_new_files(self.tg, self.cfg, self.chat_id, self.cwd, before, sink.touched,
                            started_at, requested, sink.existed)
        self._classify_outcome(outcome)
        return outcome

    def _command(self, send_files):
        """(argv, prompt) of this turn, approvals wired in; shows the card right away."""
        prompt, backend, st = self.prompt, self.backend, self.st
        if send_files and not prompt.lstrip().startswith("/"):
            # teach the agent the [[send: path]] marker; not after the agent's own slash
            # command (/model, /compact): it would read the note as the command's arguments
            prompt += outputs.SEND_HINT
        argv = backend.build_argv(self.cfg, prompt, self.cwd, self.session, st)
        st.allow_all_once = False                # one run only, consumed by build_argv
        if self.approval_key:
            if backend.name == "claude":
                argv = add_options(argv, approvals.BROKER.claude_argv(self.approval_key))
            else:                                 # Cursor over ACP: the bridge asks the bot
                argv = backend.approval_argv(argv, approvals.BROKER.path, self.approval_key)
        if self.card is not None:
            self.card.update(force=True)         # the card appears as soon as the run starts
        return argv, prompt

    def _start(self, argv, prompt):
        """Launch the CLI and the threads that read it, watch it and time it out. Returns
        an error text when nothing could be started."""
        launched = False
        try:
            argv, stdin_text, err = self.launch(argv, prompt)
            launched = err is None
        finally:
            # the CLI never started (not found, refused, an exception): the card must not
            # keep "starting…" and a Stop button for a run that does not exist
            if not launched and self.card is not None:
                self.card.finish("failed")
        if err is not None:
            return err
        p, st = self.p, self.st
        oscompat.track(p)                       # Windows: the run's Job Object
        self.journal(pid=getattr(p, "pid", None))
        if stdin_text is not None:              # Windows: a prompt too long for argv
            threading.Thread(target=feed_stdin, args=(p, stdin_text), daemon=True).start()
        st.proc = p
        if st.cancelled:                       # /cancel arrived while the CLI was starting
            self.killpg()
        err_lines = self.err_lines
        threading.Thread(target=lambda: err_lines.extend(p.stderr) if p.stderr else None,
                         daemon=True).start()
        if self.cfg.timeout_sec > 0:
            self.hard_timer = threading.Timer(self.cfg.timeout_sec, self.killpg)
            self.hard_timer.daemon = True
            self.hard_timer.start()
        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.reader, daemon=True).start()
        return None

    def _deliver_answer(self):
        """Close the card and send what the agent said; returns (session, error or None)."""
        sink, st = self.sink, self.st
        held = ""
        if self.card is not None:
            with self.buf_lock:
                held, self.held = "\n\n".join(t for t in self.held if t.strip()), []
            self.card.finish("stopped" if st.cancelled else
                             "done" if sink.result and not sink.err else "failed")
        if sink.result:
            self._send_answer(held)
            outcome = (sink.session, None)
        elif st.cancelled:
            outcome = (sink.session, None)
        else:
            outcome = (sink.session, self._salvage(held))
        if self.card is not None:
            self.card.close_spare("✅" if sink.result else "🛑" if st.cancelled else "⚠️")
        return outcome

    def _salvage(self, held):
        """No final result (the CLI died or was cut off): send what there is. Returns the
        error text for the app, or None."""
        sink = self.sink
        if held.strip():
            self.send_words(outputs.strip_send_markers(held))
            self.said += "\n" + held
        salvage = (sink.answer or sink.partial).strip()
        if salvage:
            if not self.shown(salvage):
                self.tg.send(self.chat_id, outputs.strip_send_markers(salvage))
            self.tg.send(self.chat_id, "⚠️ (turn may be incomplete)")
            return None
        if sink.err and is_auth_error(sink.err):
            # the "not logged in" notice (with Log in in Pro) follows: the raw HTTP 401
            # text in front of it was noise
            return None
        if sink.err:
            return f"⚠️ {self.backend.name} error: {sink.err}"
        tail = "".join(self.err_lines)[-800:]
        return f"⚠️ Request interrupted (no final answer).\n{tail}"

    def _send_answer(self, held):
        """The turn has its result: send the answer unless it is already in the chat, then
        the footer. Exactly one of them notifies."""
        tg, chat_id = self.tg, self.chat_id
        answer = (self.sink.answer or "").strip()
        quiet_answer = False                     # the answer went out silently earlier
        if held.strip():                         # the agent's last words: notify with them
            answered = not answer or "".join(answer.split()) in "".join(held.split())
            if self.send_words(outputs.strip_send_markers(held), silent=not answered) \
                    and answered:
                quiet_answer = True              # written into the card: the footer notifies
            self.said += "\n" + held
        if answer and not self.shown(answer):
            if self.send_words(outputs.strip_send_markers(answer)):
                quiet_answer = True
        elif answer and self.card is not None and not held.strip():
            quiet_answer = True                  # sent silently while the agent thought
        try:
            foot = self.footer_lines()
        except Exception as e:  # a footer must never turn an answer into an error
            logger.warning("footer: %s", e, exc_info=True)
            foot = None
        if foot:
            if quiet_answer:                     # one sound when the turn is over
                tg.send(chat_id, "\n".join(foot))
            else:
                send_quiet(tg, chat_id, "\n".join(foot))

    def _finish_process(self):
        """Reap the CLI, or hand a still-open stream to `detach` (Pro)."""
        # Decide atomically whether the turn finished or the stream is still open,
        # so we never both reap here and in the reader thread's finally.
        with self.reap_lock:
            finished = self.reader_done.is_set()
            if not finished:
                self.mark_detached()
        if not finished:
            self.detach()
        # everything - including any background callback - finished within the turn. A
        # leftover child that merely held the pipe (no native bg protocol) is stopped by
        # _reap; say so.
        elif _reap(self.p, self.term, self.killpg):
            self.tg.send(self.chat_id, "🧹 A background task was left running and has been "
                                       "stopped - it can't continue after the turn ends.")

    def _classify_outcome(self, outcome):
        """Flag a usage/rate-limit block (Pro: auto-continue at reset) or a CLI that is not
        logged in (Pro: one-tap re-login) on the chat state."""
        sink, st = self.sink, self.st
        # The agent's answer only counts when the turn failed: a normal answer about HTTP
        # 401 or rate limiting once gave a false "not logged in" (live E2E). The error
        # channels (stderr, the CLI's error) count always.
        result = sink.result if isinstance(sink.result, dict) else {}
        failed = not sink.result or bool(result.get("is_error"))
        blocked_text = " ".join(filter(None, [
            sink.answer if failed else "", sink.err, outcome[1],
            "".join(self.err_lines)[-1500:]]))
        if is_limit_text(blocked_text) or is_limit_answer(sink.answer):
            st.limit_hit = True
            st.limit_reset_epoch = self.backend.limit_reset_epoch(self.cfg)
        else:
            st.limit_hit = False
            st.limit_reset_epoch = 0.0
        st.auth_failed = bool(blocked_text) and is_auth_error(blocked_text)


def run_stream(tg, cfg, backend, prompt, cwd, session, chat_id, st, runner_cls=None):
    """Run one turn with `runner_cls` (default: the free-edition Runner)."""
    cls = runner_cls or Runner
    return cls(tg, cfg, backend, prompt, cwd, session, chat_id, st).run()
