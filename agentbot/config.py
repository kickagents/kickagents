"""Central configuration, read once from environment variables."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, MutableMapping
from dataclasses import dataclass, field
from typing import TypeVar

from . import envfile

logger = logging.getLogger(__name__)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


EXIT_CONFIG = 78             # sysexits EX_CONFIG: the service managers do not restart it


class ConfigError(SystemExit):
    """A wrong setting. Uncaught it prints its text and exits 1, like sys.exit(text);
    app.main() turns it into exit 78, so the bot is not restarted over and over
    (see crashguard)."""


def _env_any(names: Iterable[str], default: str = "") -> str:
    for name in names:
        if name in os.environ:
            return os.environ[name]
    return default


# The folder that holds the `agentbot` package: the source checkout or release tarball, or
# site-packages after `pip install`.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def is_checkout(root: str = ROOT) -> bool:
    """True when the bot runs from a copy of the repository or the release tarball (what
    install.sh, start.sh and the Windows scripts use), False for a `pip install`."""
    return os.path.isfile(os.path.join(root, "bin", "bot.py"))


def app_dir(root: str = ROOT) -> str:
    """Where the bot keeps its own files (secrets.env, the Pro package): the folder of the
    code for a checkout, as always; ~/.kickagents for a `pip install`, never site-packages."""
    return root if is_checkout(root) else os.path.join(os.path.expanduser("~"), ".kickagents")


def pro_path(environ: MutableMapping[str, str] | None = None) -> str:
    """Where the optional Pro package lives: KICKAGENTS_PRO_PATH, or `pro/` in app_dir()."""
    environ = os.environ if environ is None else environ
    return os.path.expanduser(environ.get("KICKAGENTS_PRO_PATH") or os.path.join(app_dir(), "pro"))


def load_app_env(environ: MutableMapping[str, str] | None = None, root: str = ROOT) -> list[str]:
    """`pip install` only: create app_dir() (0700) and read its secrets.env into the
    environment (a value already set in the environment wins). A checkout does nothing
    here: start.sh, launchd, systemd and bin/supervise.py load secrets.env themselves.
    Returns the names it set."""
    environ = os.environ if environ is None else environ
    if is_checkout(root):
        return []
    try:                                      # the setup wizard saves settings here
        os.makedirs(app_dir(root), mode=0o700, exist_ok=True)
    except OSError as e:
        logger.warning("cannot create %s: %s", app_dir(root), e)
    path = environ.get("TG_AGENT_SECRETS_FILE") or os.path.join(app_dir(root), "secrets.env")
    added = []
    for name, value in envfile.read(path).items():
        if name not in environ:
            environ[name] = value
            added.append(name)
    environ.setdefault("TG_AGENT_SECRETS_FILE", path)
    return added


def default_cursor_bin(environ: MutableMapping[str, str] | None = None) -> str:
    """Where Cursor's installer puts its CLI: ~/.local/bin on macOS/Linux,
    %LOCALAPPDATA%\\cursor-agent on Windows (a .cmd launcher, see oscompat.resolve_argv)."""
    environ = os.environ if environ is None else environ
    if os.name == "nt" and environ.get("LOCALAPPDATA"):
        return os.path.join(environ["LOCALAPPDATA"], "cursor-agent", "cursor-agent.cmd")
    return os.path.expanduser("~/.local/bin/cursor-agent")


def _cursor_bin(raw: str) -> str:
    """TG_AGENT_CURSOR_BIN, or the system's default when it is empty. The old template's
    "$HOME/.local/bin/cursor-agent" also means the default when nothing is there: on
    Windows (Cursor lives in %LOCALAPPDATA%) secrets.env of an existing install has it."""
    raw = raw.strip()
    if raw.replace("\\", "/").endswith("/.local/bin/cursor-agent") and not os.path.exists(raw):
        raw = ""
    return raw or default_cursor_bin()


def api_base() -> str:
    """Bot API server root without a trailing slash (TG_AGENT_API_BASE: self-hosted / tests)."""
    return (_env("TG_AGENT_API_BASE").strip() or "https://api.telegram.org").rstrip("/")


def api_url(token: str) -> str:
    """`<base>/bot<token>/`, or `<base>/bot<token>/test/` for a bot of Telegram's test
    environment (TG_AGENT_API_TEST=1, used by the real-Telegram E2E tests)."""
    test = "test/" if _env_bool("TG_AGENT_API_TEST", False) else ""
    return f"{api_base()}/bot{token}/{test}"

# Bot secrets that no child process needs. Removed from the bot's own environment right
# after the config is read, so agent CLIs (and every command an agent runs) never see them.
SECRET_ENV = ("TG_BOT_TOKEN", "TG_AGENT_SETUP_CODE")


def scrub_secret_env(environ: MutableMapping[str, str] | None = None) -> None:
    """Remove the bot's own secrets from the environment agents inherit."""
    environ = os.environ if environ is None else environ
    for name in SECRET_ENV:
        environ.pop(name, None)


DEFAULT_SECRETS = os.path.join(app_dir(), "secrets.env")

# Like VS Code: folders that start with a dot (.github, .claude) are shown, only clutter is
# left out. TG_AGENT_HIDE replaces the list (names or patterns like ".*"; empty shows all).
DEFAULT_HIDE = (".git", ".DS_Store", "__pycache__", "node_modules")


def upload_dir() -> str:
    """Where files the owner sends the bot are saved (outside every project, private 0700).
    Claude may read it without asking: they are the owner's own files."""
    return os.path.expanduser("~/.telegram-agent-bot-files")


@dataclass(frozen=True)
class Project:
    name: str
    path: str


@dataclass
class Config:
    bot_token: str
    allowed_ids: set[int]
    start_dir: str
    home_dir: str
    default_backend: str
    permission_mode: str
    allowed_tools: str
    disallowed_tools: str
    max_budget_usd: str
    timeout_sec: int
    max_prompt_len: int
    stream_flush_sec: float
    tg_style: str
    log_path: str
    # backends
    claude_bin: str
    cursor_bin: str
    codex_bin: str
    api: str = field(default="")
    api_base: str = "https://api.telegram.org"   # Bot API server (TG_AGENT_API_BASE: self-hosted / tests)
    projects: tuple[Project, ...] = field(default_factory=tuple)
    restrict_to_project: bool = True
    menu_commands: tuple[str, ...] = field(default_factory=tuple)
    send_generated_files: bool = True
    redact_secrets: bool = True
    approvals: bool = True          # Claude asks the owner in Telegram before gated tools
    approval_timeout_sec: int = 600
    progress: str = "card"          # "card" (one edited message per run) | "messages"
    keyboard: bool = True           # quick buttons under the text field (TG_AGENT_KEYBOARD=0: off)
    sandbox: bool = False           # run Cursor/Codex inside their own OS sandbox
    license_file: str = ""          # where /license stores a Pro key (read by Pro)
    license_server: str = "https://license.kickagents.com"  # Pro download; "" = off
    pro_dir: str = ""               # where the Pro package lives (downloaded into)
    secrets_path: str = ""          # secrets.env the wizard saves settings to
    setup_code: str = ""            # one-time pairing code written by the installer
    hide: tuple[str, ...] = DEFAULT_HIDE      # names Folders/Files leave out (TG_AGENT_HIDE)

    @classmethod
    def from_env(cls) -> Config:
        """Read every setting; exits with a `[fatal]` line on a value it cannot use."""
        token = _env("TG_BOT_TOKEN")
        if not token:
            raise ConfigError("[fatal] TG_BOT_TOKEN is not set")
        ids_raw = _env("TG_ALLOWED_USER_IDS")
        ids = {int(x) for x in ids_raw.replace(",", " ").split() if x.strip().isdigit()}
        home = os.path.realpath(os.path.expanduser("~"))
        base_dir = os.path.realpath(os.path.expanduser(os.path.expandvars(
            _env_any(("TG_AGENT_BASE_DIR", "TGCLAUDE_BASE_DIR"), "~")
        )))
        projects = _parse_projects(_env("TG_AGENT_PROJECTS"))
        free_navigation = _free_navigation(projects)
        start_dir = projects[0].path if projects else base_dir
        cfg = cls(
            bot_token=token,
            allowed_ids=ids,
            start_dir=start_dir,
            home_dir=home,
            default_backend=_parse_default_backend(
                _env_any(("TG_AGENT_DEFAULT_AGENT", "TG_AGENT_DEFAULT_BACKEND"))
            ),
            permission_mode=_env_any(("TG_AGENT_CLAUDE_PERMISSION_MODE", "TGCLAUDE_PERMISSION_MODE"),
                                     "acceptEdits"),
            allowed_tools=_env_any(("TG_AGENT_CLAUDE_ALLOWED_TOOLS", "TGCLAUDE_ALLOWED_TOOLS")),
            disallowed_tools=_env_any(("TG_AGENT_CLAUDE_DISALLOWED_TOOLS", "TGCLAUDE_DISALLOWED_TOOLS")),
            max_budget_usd=_env_any(("TG_AGENT_CLAUDE_MAX_BUDGET_USD", "TGCLAUDE_MAX_BUDGET_USD")),
            timeout_sec=_env_number(("TG_AGENT_TIMEOUT_SEC", "TGCLAUDE_TIMEOUT_SEC"), 0),
            max_prompt_len=_env_number(("TG_AGENT_MAX_PROMPT_LEN", "TGCLAUDE_MAX_PROMPT_LEN"), 32000),
            stream_flush_sec=_env_number(("TG_AGENT_STREAM_FLUSH_SEC", "TGCLAUDE_STREAM_FLUSH_SEC"), 3.0),
            tg_style=_env_any(("TG_AGENT_CLAUDE_TG_STYLE", "TGCLAUDE_TG_STYLE"), _DEFAULT_STYLE),
            log_path=os.path.expanduser(os.path.expandvars(
                _env_any(("TG_AGENT_LOG", "TGCLAUDE_LOG"), "~/.telegram-agent-bot-audit.log")
            )),
            claude_bin=_env_any(("TG_AGENT_CLAUDE_BIN", "TGCLAUDE_CLAUDE_BIN"), "claude"),
            cursor_bin=_cursor_bin(_env_any(("TG_AGENT_CURSOR_BIN", "TGCLAUDE_CURSOR_BIN"))),
            codex_bin=_env_any(("TG_AGENT_CODEX_BIN", "TGCLAUDE_CODEX_BIN"), "codex"),
            projects=projects,
            restrict_to_project=not free_navigation,
            menu_commands=_parse_menu_commands(_env("TG_AGENT_MENU_COMMANDS")),
            send_generated_files=_env_bool("TG_AGENT_SEND_FILES", True),
            redact_secrets=_env_bool("TG_AGENT_REDACT_SECRETS", True),
            sandbox=_env_bool("TG_AGENT_SANDBOX", False),
            approvals=_env_bool("TG_AGENT_APPROVALS", True),
            keyboard=_env_bool("TG_AGENT_KEYBOARD", True),
            approval_timeout_sec=_env_number(("TG_AGENT_APPROVAL_TIMEOUT_SEC",), 600),
            progress=("messages" if _env("TG_AGENT_PROGRESS").strip().lower() == "messages"
                      else "card"),
            license_server=(os.environ["KICKAGENTS_LICENSE_SERVER"].strip()
                            if "KICKAGENTS_LICENSE_SERVER" in os.environ
                            else "https://license.kickagents.com"),
            pro_dir=pro_path(),
            license_file=os.path.expanduser(_env("KICKAGENTS_LICENSE_FILE")
                                            or "~/.kickagents/license.key"),
            secrets_path=os.path.expanduser(_env("TG_AGENT_SECRETS_FILE") or DEFAULT_SECRETS),
            setup_code=_env("TG_AGENT_SETUP_CODE").strip(),
            hide=(tuple(_env("TG_AGENT_HIDE").replace(",", " ").split())
                  if "TG_AGENT_HIDE" in os.environ else DEFAULT_HIDE),
        )
        cfg.api_base = api_base()
        cfg.api = api_url(token)
        return cfg


def _parse_projects(raw: str) -> tuple[Project, ...]:
    projects = []
    seen = set()
    for chunk in raw.replace("\n", ";").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" in chunk:
            name, path = chunk.split("=", 1)
            name = name.strip()
            path = path.strip()
        else:
            path = chunk
            name = ""
        real = os.path.realpath(os.path.expanduser(os.path.expandvars(path)))
        if not os.path.isdir(real):
            raise ConfigError(f"[fatal] TG_AGENT_PROJECTS path is not a directory: {real}")
        name = name or os.path.basename(real) or real
        key = name.lower()
        if key in seen:
            raise ConfigError(f"[fatal] TG_AGENT_PROJECTS contains duplicate project name: {name}")
        seen.add(key)
        projects.append(Project(name=name, path=real))
    return tuple(projects)


FREE_NAVIGATION_WARNING = (
    "Free navigation is ON: the agent can reach every folder your OS user can. "
    "Set TG_AGENT_PROJECTS to limit it to chosen projects."
)


def _free_navigation(projects: tuple[Project, ...]) -> bool:
    """Safe by default: the bot is confined to TG_AGENT_PROJECTS. Free navigation over the
    whole disk is an explicit opt-in (TG_AGENT_FREE_NAVIGATION=1, or the older
    TG_AGENT_RESTRICT_TO_PROJECT=0), so a leaked chat never exposes $HOME by accident.
    With no projects and no opt-in the bot starts in setup mode: it runs no agent until
    the owner picks projects in the Telegram setup wizard."""
    free = _env_bool("TG_AGENT_FREE_NAVIGATION", False) or \
        not _env_bool("TG_AGENT_RESTRICT_TO_PROJECT", True)
    if not projects and not free:
        logger.info("No projects configured yet: the bot runs nothing until you pick "
                    "projects in Telegram (/setup) or set TG_AGENT_PROJECTS.")
    if free:
        logger.warning(FREE_NAVIGATION_WARNING)
    return free


def _parse_default_backend(raw: str) -> str:
    backend = raw.strip().lower()
    if backend and backend not in ("claude", "cursor", "codex"):
        raise ConfigError("[fatal] TG_AGENT_DEFAULT_AGENT must be one of: claude, cursor, codex")
    return backend


def _parse_menu_commands(raw: str) -> tuple[str, ...]:
    if not raw.strip():
        return ()
    allowed = {
        "project", "cd", "pwd", "ls", "cat", "new", "resume", "model",
        "claude", "cursor", "codex", "cancel", "bg", "login", "stop", "limits", "whoami", "help",
        "setup", "diag", "menu", "license",
    }
    commands = []
    for item in raw.replace(",", " ").replace(";", " ").split():
        cmd = item.strip().lower().lstrip("/")
        if not cmd:
            continue
        if cmd not in allowed:
            raise ConfigError(f"[fatal] TG_AGENT_MENU_COMMANDS contains unknown command: {cmd}")
        if cmd not in commands:
            commands.append(cmd)
    return tuple(commands)


_Number = TypeVar("_Number", int, float)


def _env_number(names: tuple[str, ...], default: _Number) -> _Number:
    """A numeric setting of the default's type (the first of `names` that is set); an empty
    value is the default. A value that is not a number stops the bot with a clear `[fatal]`
    line instead of a traceback."""
    name = next((n for n in names if n in os.environ), names[0])
    raw = _env(name).strip()
    if not raw:
        return default
    try:
        return type(default)(raw)
    except ValueError:
        kind = "a whole number" if isinstance(default, int) else "a number"
        raise ConfigError(f"[fatal] {name} must be {kind}, not {raw!r}") from None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


# Appended to Claude's system prompt (TG_AGENT_CLAUDE_TG_STYLE replaces it, "" turns it off):
# formatting that reads well in a Telegram chat on a phone, nothing about what to say.
_DEFAULT_STYLE = (
    "Your reply is shown in a Telegram chat, often on a phone, not in a terminal. "
    "Format for that: use **bold** for section headers and labels; put code, commands and "
    "file contents in fenced blocks with a language tag (for example ```python or ```sh), "
    "and keep prose out of code blocks; leave a blank line between sections; keep lines "
    "and paragraphs short."
)
