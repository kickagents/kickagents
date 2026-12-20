"""Per-chat state - a typed dataclass instead of an ad-hoc dict."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ChatState:
    cwd: str
    backend: str = "claude"                 # claude | cursor | codex
    backend_chosen: bool = False            # runtime-only when no default agent is configured
    pending_action: str = ""                # new | resume | model after one-time agent choice
    active: bool = False
    session: str | None = None              # current session/thread id for --resume
    # per-backend model/effort overrides ("" = backend default)
    claude_model: str = ""
    cursor_model: str = ""
    codex_model: str = ""
    claude_effort: str = ""
    cursor_effort: str = ""
    codex_effort: str = ""
    # running request
    proc: object = None                     # subprocess.Popen while a request runs
    running: bool = False
    cancelled: bool = False
    bg: object = None                       # detached background task {proc, kill, names}
    journal: object = None                  # callable(**fields) while a run goes on: the
                                            # restart journal learns the card and the pid
    # usage-limit auto-continue
    auth_failed: bool = False               # last turn failed: CLI not authenticated
    awaiting_auth_code: bool = False        # a login is running and may want a code
    incoming_message_id: int = 0            # message being handled (transient): lets the
                                            # "text" hook delete a pasted login code
    limit_hit: bool = False                 # last turn was blocked by a usage/rate limit
    limit_reset_epoch: float = 0.0          # when that limit resets (epoch secs, 0 = unknown)
    pending_continue: dict | None = None    # armed auto-continue {prompt, session, fire_at}
    # /ls browser paging (transient, not persisted)
    ls_path: str = ""
    ls_page: int = 0
    # inline-button token map (token -> value) for folders (cd*) and models (mdl*)
    nav_counter: int = 0
    nav_map: dict = field(default_factory=dict)
    skillmap: dict = field(default_factory=dict)     # claude /skill shortcuts
    # pending /resume selection
    resume_files: list | None = None
    resume_kind: str = "claude"
    # a task sent while no agent was active, kept until the project/agent is picked
    pending_prompt: dict | None = None
    # the owner allowed the blocked actions: the next run of Cursor/Codex runs unrestricted
    allow_all_once: bool = False
    ui_page: int | None = None              # project list page in the home panel (transient)
    keyboard: str = ""                      # the quick-button layout this chat has
    setup_prompted: float = 0.0             # when startup last sent the setup wizard (epoch)
    blocked_actions: list = field(default_factory=list)     # shown with Allow and continue
    # last tapped (message_id, callback data, monotonic time): ignores double taps
    last_tap: tuple = ()
    # bumped whenever the conversation context changes (/cd, /reset, backend switch);
    # a worker only writes its session back if the generation is unchanged since spawn.
    gen: int = 0
    # random per-button tokens (transient, never persisted, so a button from before a
    # restart or from an earlier run never matches): the Stop button of the current run
    # (`r:stop:<run_token>`) and the current "Allow and continue" offer (`ab:<key>:y|n`)
    run_token: str = ""
    blocked_key: str = ""
    # off while the model picker (Pro) is not loaded: the saved choice is kept, not used
    model_choice: bool = True

    def model_for(self, backend):
        if not self.model_choice:
            return ""
        return {"claude": self.claude_model, "cursor": self.cursor_model,
                "codex": self.codex_model}.get(backend, "")

    def set_model(self, backend, mid):
        setattr(self, f"{backend}_model", mid)

    def effort_for(self, backend):
        if not self.model_choice:
            return ""
        return {"claude": self.claude_effort, "cursor": self.cursor_effort,
                "codex": self.codex_effort}.get(backend, "")

    def set_effort(self, backend, effort):
        setattr(self, f"{backend}_effort", effort)

    def token(self, prefix, value):
        """Register value under a short unique callback token; cap growth."""
        self.nav_counter += 1
        tok = f"{prefix}{self.nav_counter}"
        self.nav_map[tok] = value
        if len(self.nav_map) > 400:
            for k in list(self.nav_map)[:200]:
                del self.nav_map[k]
        return tok


class Store:
    """Chat-id -> ChatState."""

    def __init__(self, start_dir, default_backend=""):
        self._start_dir = start_dir
        self._default_backend = default_backend
        self._states = {}
        self.model_choice = True


    def get(self, chat_id):
        st = self._states.get(chat_id)
        if st is None:
            st = self._states[chat_id] = ChatState(cwd=self._start_dir,
                                                   model_choice=self.model_choice)
            if self._default_backend:
                st.backend = self._default_backend
                st.backend_chosen = True
        return st

    def items(self):
        return self._states.items()
