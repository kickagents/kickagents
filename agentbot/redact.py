"""Mask secrets in text before it leaves the machine for Telegram.

Agents sometimes print tokens, keys or passwords (an `.env` file, `printenv`, a config
dump). Telegram bot chats are not end-to-end encrypted, so the bot replaces anything
that looks like a credential with a short prefix plus `[hidden]` before sending it.
Pure functions, no state; applied to every outgoing text and caption by `telegram.py`.
"""

from __future__ import annotations

import re

HIDDEN = "[hidden]"

# Well-known credential formats. Order matters: specific before generic.
_TOKEN_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),                    # Anthropic keys, OAuth tokens
    re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}"),   # OpenAI
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),                  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),                   # GitLab
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                          # AWS access key id
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),              # Slack
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),                    # Google API key
    # Telegram bot token, also inside a Bot API URL (`/bot<token>/`, as in an error text)
    re.compile(r"(?<![0-9])\d{8,10}:AA[A-Za-z0-9_\-]{33}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
]

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.S,
)

_BEARER = re.compile(r"(\b(?:Bearer|Basic)\s+)([A-Za-z0-9._~+/\-]{16,}=*)")

# NAME=value / "name": "value" where the name says it is a secret. The value must be
# 8+ characters and contain a letter, so "max_tokens: 4096" is left alone.
_ASSIGNMENT = re.compile(
    r"""(?ix)
    (\b[A-Za-z0-9_.\-]*(?:password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key|
        private[_\-]?key|client[_\-]?secret|auth)[A-Za-z0-9_\-]*["']?\s*[:=]\s*)
    (["']?)
    ((?=[^\s"'<>,;]*[A-Za-z])[^\s"'<>,;]{8,})
    \2
    """
)

# Database / service URLs with an inline password: scheme://user:pass@host
_URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]{3,})(@)")


def _mask(secret):
    keep = secret[:4] if len(secret) >= 12 else ""
    return f"{keep}{HIDDEN}"


def redact(text):
    """Return `text` with credentials masked. Never raises on ordinary strings."""
    if not text:
        return text
    text = _PRIVATE_KEY.sub("[private key hidden]", text)
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(lambda m: _mask(m.group(0)), text)
    text = _BEARER.sub(lambda m: m.group(1) + _mask(m.group(2)), text)
    text = _URL_PASSWORD.sub(lambda m: m.group(1) + HIDDEN + m.group(3), text)
    text = _ASSIGNMENT.sub(
        lambda m: m.group(1) + m.group(2) + (m.group(3) if HIDDEN in m.group(3)
                                             else _mask(m.group(3))) + m.group(2),
        text,
    )
    return text
