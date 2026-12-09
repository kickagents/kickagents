"""Quick buttons under the text field (a persistent reply keyboard, like @BotFather's).

Four buttons are always at hand: the home panel, a new session, folders (or projects) and
Stop. Everything else lives on the 🏠 Menu panel, so the keyboard stays small. A tap sends
the button's label as a normal message; `command_for` turns the exact label back into a
command before anything else looks at the text, so a typed task is never mistaken for a
button. The keyboard is sent once per layout and remembered per chat (it survives
restarts); TG_AGENT_KEYBOARD=0 turns it off.
"""

LABELS = {
    "🏠 Menu": "/menu",
    "🆕 New session": "/new",
    "📂 Folders": "/cd",
    "📁 Projects": "/project",
    "⏹ Stop": "/cancel",
}


def layout(app):
    folders = "📂 Folders" if "/cd" in app.hooks.commands else "📁 Projects"
    return [["🏠 Menu", "🆕 New session"], [folders, "⏹ Stop"]]


def signature(rows):
    return "|".join(",".join(r) for r in rows)


def command_for(app, text):
    """The command behind a quick button, or None for anything typed."""
    cmd = LABELS.get((text or "").strip())
    if cmd == "/cd" and "/cd" not in app.hooks.commands:
        return "/project"                         # an old keyboard after Pro ended
    return cmd


def markup(rows):
    return {"keyboard": [[{"text": t} for t in r] for r in rows], "is_persistent": True,
            "resize_keyboard": True, "input_field_placeholder": "Type a task for the agent"}


def ensure(app, chat_id, st, force=False):
    """Send the quick buttons if this chat does not have the current layout yet."""
    if not getattr(app.cfg, "keyboard", True):
        return False
    rows = layout(app)
    sig = signature(rows)
    if st.keyboard == sig and not force:
        return False
    send = getattr(app.tg, "send_keyboard", None)
    if send is None or not send(chat_id, "⌨️ Quick buttons are under the text field. "
                                         "Everything else: 🏠 Menu.", markup(rows)):
        return False
    st.keyboard = sig
    app.persist.save_chat(chat_id, st)
    return True
