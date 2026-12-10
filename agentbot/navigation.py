"""Project boundary and /project. Browsing (/cd, /ls, /cat) is Pro."""

import fnmatch
import os


def is_hidden(cfg, name):
    """True for a name Folders and Files leave out (TG_AGENT_HIDE, see config.DEFAULT_HIDE)."""
    from .config import DEFAULT_HIDE
    return any(fnmatch.fnmatchcase(name, p) for p in getattr(cfg, "hide", DEFAULT_HIDE))


def project_for_path(cfg, path):
    """Return the configured project containing path, or None."""
    real = os.path.realpath(path)
    for project in cfg.projects:
        try:
            if os.path.commonpath((project.path, real)) == project.path:
                return project
        except ValueError:
            continue
    return None


def is_allowed_path(cfg, path):
    """Project allowlist check. With free navigation everything is allowed; with the
    allowlist and no projects yet (setup mode) nothing is."""
    if not getattr(cfg, "restrict_to_project", True):
        return True
    return project_for_path(cfg, path) is not None


def _project_by_name(cfg, name):
    target = name.strip().lower()
    for project in cfg.projects:
        if project.name.lower() == target:
            return project
    return None


def project_root(cfg, st):
    project = project_for_path(cfg, st.cwd)
    return project.path if project else cfg.start_dir


def enter_dir(st, real):
    """Move into a directory: turns the agent off and clears the session/context."""
    st.cwd = real
    st.active = False
    st.session = None
    st.gen += 1                    # invalidate any in-flight worker's session write-back


def send_projects(tg, cfg, st, chat_id):
    """Show configured projects as buttons."""
    if not cfg.projects:
        tg.send(chat_id, "No configured projects. Set TG_AGENT_PROJECTS in secrets.env.")
        return
    current_project = project_for_path(cfg, st.cwd)
    rows = [[{"text": project.name,
              "callback_data": "prj:" + st.token("prj", project.path)}]
            for project in cfg.projects]
    current = f"\nCurrent: {current_project.name}" if current_project else ""
    tg.send_markup(chat_id, f"📁 Projects{current}\nTap a project:",
                   {"inline_keyboard": rows})


