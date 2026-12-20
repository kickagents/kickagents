"""Mask secret-looking files before the bot attaches them to the chat.

New files an agent creates are sent automatically (`agent._send_new_files`). A new `.env`,
`credentials.json` or private key would otherwise go to Telegram as is, and bot chats are
not end-to-end encrypted. This module is the one place that says which file names look
secret and how such a file is turned into something safe to send:

- text with `KEY=VALUE` / `KEY: VALUE` lines keeps the keys, comments and empty values;
  every value becomes `***` and other content lines become `***` too;
- private keys and certificates (a PEM block), binary keystores and files that are not
  UTF-8 text are not sent at all: the caller sends a short note instead;
- well-known token formats left anywhere (comments included) are masked by `redact.py`.

Pure functions apart from reading the file; nothing is ever written into the project.
"""

from __future__ import annotations

import fnmatch
import os
import re

from . import redact

MASK = "***"
MAX_MASK_BYTES = 1024 * 1024        # bigger "secret" files are never sent, only noted

# Exact base names (compared lower-case).
SECRET_NAMES = frozenset({
    ".env", "secrets.env", "credentials.json", "credentials", "client_secret.json",
    "service-account.json", ".npmrc", ".netrc", "_netrc", ".pypirc", ".pgpass",
    ".git-credentials", ".htpasswd", ".dockercfg",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk",
})
# Shell-style patterns on the base name (lower-case).
SECRET_GLOBS = (
    ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "*.p8", "*.ppk", "*.gpg", "secrets.*", "*.secrets", "*credentials*.json",
    "client_secret*.json",
)
# Never readable as text: always a note, never the content.
BINARY_KEYSTORE_GLOBS = ("*.p12", "*.pfx", "*.jks", "*.keystore", "*.gpg")
# Public halves and templates people share on purpose.
NOT_SECRET_GLOBS = ("*.pub", "*.env.example", ".env.example", ".env.sample", ".env.template",
                    "*.env.sample", "*.env.template", ".env.dist")

_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----")
_STRUCTURE = re.compile(r"^[\s{}\[\],]*$")                  # JSON/YAML brackets only
_COMMENT = re.compile(r"^\s*[#;]")   # not "//": npmrc lines start with it
# "key": value / key: value (YAML, JSON). Strict key, so "FOO=a:b" is not split at ':'.
_COLON = re.compile(r"""^(\s*(?:-\s+)?["']?[A-Za-z0-9_.\-@$]+["']?\s*:(?:\s+|(?=["'{\[])|$))(.*)$""")
# KEY=VALUE, `export KEY=VALUE`, npmrc `//host/:_authToken=VALUE`.
_EQUALS = re.compile(r"^(\s*(?:export\s+)?[^=\s#;][^=]*?\s*=\s*)(.*)$")
# netrc: machine h login u password p (any order, one line or several).
_NETRC = re.compile(r"\b(login|password|passwd|account)(\s+)(\S+)")


def _match(name, globs):
    return any(fnmatch.fnmatchcase(name, g) for g in globs)


def is_secret_file(path):
    """True when the file name looks like it holds credentials."""
    name = os.path.basename(path or "").lower()
    if not name or _match(name, NOT_SECRET_GLOBS):
        return False
    return name in SECRET_NAMES or _match(name, SECRET_GLOBS)


def _mask_value(value):
    """`***` in place of a value; keeps quotes, a trailing comma and empty values."""
    body = value.rstrip()
    tail = ""
    if body.endswith(","):
        body, tail = body[:-1].rstrip(), ","
    if not body or body in ('""', "''", "{", "[", "{}", "[]", "null", "~"):
        return value
    if len(body) >= 2 and body[0] == body[-1] and body[0] in "\"'":
        return f"{body[0]}{MASK}{body[0]}{tail}"
    return MASK + tail


def mask_text(text):
    """Keys, comments and structure kept; every value and any other line masked."""
    out = []
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        end = line[len(bare):]
        if not bare.strip() or _COMMENT.match(bare) or _STRUCTURE.match(bare):
            out.append(line)
            continue
        m = _COLON.match(bare) or _EQUALS.match(bare)
        if m:
            out.append(m.group(1) + _mask_value(m.group(2)) + end)
        elif _NETRC.search(bare):
            out.append(_NETRC.sub(lambda n: n.group(1) + n.group(2) + MASK, bare) + end)
        else:
            out.append(MASK + end)
    return redact.redact("".join(out))


def masked_content(path):
    """What may be sent for a secret file: masked text (str), or None for a note only
    (a private key or certificate, a binary keystore, non-UTF-8 or very large content,
    an unreadable file)."""
    if _match(os.path.basename(path).lower(), BINARY_KEYSTORE_GLOBS):
        return None
    try:
        if os.path.getsize(path) > MAX_MASK_BYTES:
            return None
        with open(path, "rb") as f:
            data = f.read()
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if "\x00" in text or _PEM.search(text):
        return None
    return mask_text(text)
