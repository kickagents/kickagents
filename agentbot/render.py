"""Telegram-safe rendering: markdown -> HTML, message splitting, small formatters.

All functions here are pure (no I/O) and are the most heavily unit-tested part of
the app - the parsing/formatting heuristics live here and nowhere else.
"""

import re
from datetime import datetime

TG_LIMIT = 3500                       # split threshold in UTF-16 units (Telegram: 4096)

_RE_HEADER = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
_RE_BULLET = re.compile(r"^(\s*)[-*+]\s+")
_RE_CODE = re.compile(r"`([^`\n]+?)`")
_RE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_RE_RULE = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_RE_KEPT = re.compile("\x00(\\d+)\x00")
_SEVERITY_CHARS = "🔴🟠🟡🔵🟢🟣🟤⚪⚫"


# OSC-8 hyperlinks carry the URL *inside* the escape (\x1b]8;;URL\x07text...),
# so unwrap those first - the link is exactly what we want to keep.
_RE_OSC8 = re.compile(r"\x1b\]8;;([^\x07\x1b]*)(?:\x07|\x1b\\)")
_RE_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
                      r"|[\x00-\x08\x0b\x0c\x0e-\x1f]")


def strip_ansi(text):
    """Plain text from terminal output, keeping URLs that OSC-8 hides in escapes."""
    text = _RE_OSC8.sub(lambda m: (m.group(1) + " ") if m.group(1) else "", text or "")
    return _RE_ANSI.sub("", text)


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fmt_prose(text):
    """markdown paragraphs -> Telegram HTML (bold, headers, lists, inline code,
    and `>` blockquotes rendered as Telegram <blockquote>)."""
    text = text.replace("\x00", "")          # reserved for the inline-code placeholders
    lines, quote = [], []

    def flush_quote():
        if quote:
            lines.append("<blockquote>" + "\n".join(quote) + "</blockquote>")
            quote.clear()

    for line in text.split("\n"):
        if line.lstrip().startswith(">"):
            quote.append(esc(line.lstrip()[1:].lstrip()))
            continue
        flush_quote()
        m = _RE_HEADER.match(line)
        if m:
            lines.append("<b>" + esc(m.group(2).strip()) + "</b>")
        else:
            lines.append(_RE_BULLET.sub(r"\1• ", esc(line)))
    flush_quote()
    out = "\n".join(lines)
    # inline code first, kept out of the bold pass: `a**b` **c** once became
    # <code>a<b>b</code> c</b>, crossed tags that Telegram refuses (CORE-E2E-20)
    codes = []

    def keep(m):
        codes.append("<code>" + m.group(1) + "</code>")
        return f"\x00{len(codes) - 1}\x00"

    out = _RE_CODE.sub(keep, out)
    out = _RE_BOLD.sub(lambda m: "<b>" + m.group(1) + "</b>", out)
    return _RE_KEPT.sub(lambda m: codes[int(m.group(1))], out)


def md_to_html(text):
    """Convert markdown (incl. ``` blocks) to safe Telegram HTML. The block
    language is preserved (```java -> highlighting). Text must arrive whole, with
    balanced ``` fences (splitting is done by split_md)."""
    res = []
    for i, part in enumerate(text.split("```")):
        if i % 2 == 1:                       # inside triple backticks - code
            body, lang = part, ""
            if "\n" in body:
                first, rest = body.split("\n", 1)
                f = first.strip()
                if f and " " not in f and len(f) < 15:
                    lang, body = f, rest
            inner = esc(body.strip("\n"))
            res.append(f'<pre><code class="language-{esc(lang)}">{inner}</code></pre>'
                       if lang else f"<pre>{inner}</pre>")
        else:
            res.append(_fmt_prose(part))
    return "".join(res).strip()


def strip_tags(html):
    s = re.sub(r"<[^>]+>", "", html)
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def is_section_start(line):
    """Whether the line starts a logical block (a finding / section)."""
    s = line.strip()
    if not s:
        return False
    if s[0] in _SEVERITY_CHARS:
        return True
    if re.match(r"#{1,6}\s", s) or _RE_RULE.match(s) or s.startswith("**[") \
            or s.startswith("─"):
        return True
    return False


def tg_len(text):
    """Length as Telegram counts it (message limits, entity offsets): UTF-16 code units,
    so a character beyond U+FFFF (most emoji) counts twice."""
    return len(text.encode("utf-16-le")) // 2


def _hard_split(line, limit):
    """Cut one line into pieces of at most `limit` UTF-16 units (never inside a character)."""
    pieces, cur, units = [], [], 0
    for ch in line:
        w = 2 if ord(ch) > 0xFFFF else 1
        if units + w > limit and cur:
            pieces.append("".join(cur))
            cur, units = [], 0
        cur.append(ch)
        units += w
    pieces.append("".join(cur))
    return pieces


def split_md(text, limit=TG_LIMIT):
    """Split markdown into messages <= limit (UTF-16 units, as Telegram counts) along the
    CommonMark/GFM block hierarchy: section/heading > blank line (paragraph) > line
    break; never split a ``` block, and never leave a heading at the end of a message."""
    lines = []
    for line in text.split("\n"):
        if tg_len(line) > limit:             # very long line -> hard split
            lines.extend(_hard_split(line, limit))
        else:
            lines.append(line)
    n = len(lines)
    if n == 0:
        return [""]
    inside, depth = [], 0
    for line in lines:
        inside.append(depth == 1)
        if line.lstrip().startswith(("```", "~~~")):
            depth ^= 1
    inside.append(depth == 1)

    def prio(b):
        if inside[b]:
            return 0                         # never split inside a code fence
        prev = lines[b - 1].strip() if b > 0 else ""
        here = lines[b].strip() if b < n else ""
        if b > 0 and is_section_start(lines[b - 1]) and not _RE_RULE.match(prev):
            return 1                         # avoid orphaning a heading at message end
        if b < n and is_section_start(lines[b]):
            return 5
        if prev == "" or here == "":
            return 4
        return 2

    msgs, start = [], 0
    while start < n:
        acc, e, best = 0, start, None
        while e < n:
            add = tg_len(lines[e]) + (1 if e > start else 0)
            if e > start and acc + add > limit:
                break
            acc += add
            e += 1
            if e < n:
                p = prio(e)
                if p and (best is None or p >= best[0]):
                    best = (p, e)
        if e >= n:
            msgs.append("\n".join(lines[start:n]))
            break
        cut = best[1] if best else e
        if cut <= start:
            cut = max(e, start + 1)
        msgs.append("\n".join(lines[start:cut]))
        start = cut
    return _balance_fences(msgs)


def _balance_fences(msgs):
    """If an oversized code block was hard-split across chunks, close the fence at
    the cut and reopen it (with the same language) on the next chunk, so every
    chunk stays valid markdown/HTML on its own."""
    out, open_lang = [], None
    for ch in msgs:
        if open_lang is not None:
            ch = f"```{open_lang}\n{ch}"
        depth, lang = 0, ""
        for ln in ch.split("\n"):
            if ln.lstrip().startswith(("```", "~~~")):
                if depth == 0:
                    lang = ln.lstrip()[3:].strip()
                depth ^= 1
        if depth == 1:                      # chunk ends inside a fence
            ch += "\n```"
            open_lang = lang
        else:
            open_lang = None
        out.append(ch)
    return [m for m in (x.strip() for x in out) if m] or [""]


def bar(pct, width=12):
    pct = max(0, min(100, int(round(pct))))
    filled = width if pct >= 100 else int(pct / 100 * width)
    return "[" + "█" * filled + "░" * (width - filled) + "]"


def ktok(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "0"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def reset_suffix(iso_str):
    """' (resets Mon 21:20, in 1h 5m)' from an ISO timestamp, local time."""
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return ""
    local = dt.astimezone()
    rel = dt.timestamp() - datetime.now().timestamp()
    if rel <= 0:
        return f" (resets {local.strftime('%a %H:%M')})"
    h, m = int(rel // 3600), int((rel % 3600) // 60)
    return f" (resets {local.strftime('%a %H:%M')}, in {h}h {m}m)" if h \
        else f" (resets {local.strftime('%a %H:%M')}, in {m}m)"


# -- secret files (secretsend.py): the warning under a masked copy or a "not sent" note --
SECRET_RISK = ("⚠️ Telegram chats are not end-to-end encrypted and are stored on Telegram's "
               "servers. Sending the unmasked file is at your own risk.")
SECRET_SEND_BUTTON = "⚠️ Send unmasked"
SECRET_KEEP_BUTTON = "Keep masked"


def secret_note(label, path, created=True):
    """A secret file that was not sent at all (a key, a certificate, binary content)."""
    what = "created (secret file, not sent)" if created else "(secret file, not sent)"
    return f"🔒 {label} {what}. It's at:\n{path}"


def secret_offer_text(label, path, masked, created=True):
    """The message with the Send unmasked / Keep masked buttons."""
    head = (f"🔒 {label} contains secrets, so the copy above has them masked." if masked
            else secret_note(label, path, created))
    return f"{head}\n\n{SECRET_RISK}"


def secret_result(text, outcome, label=""):
    """The offer message after a tap: the warning line gives way to what happened."""
    base = text.split("\n\n" + SECRET_RISK)[0]
    return base + "\n\n" + {
        "sent": "⚠️ Unmasked file sent at your request.",
        "changed": "⚠️ Unmasked file sent at your request (it changed since this message).",
        "gone": f"❌ {label} is no longer there or not allowed: nothing sent.",
        "big": f"📦 {label} is over 50 MB, too big for Telegram: nothing sent.",
        "failed": f"❌ Couldn't send {label}.",
        "expired": "(expired)",
    }[outcome]
