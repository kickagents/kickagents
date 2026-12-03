"""Download the Pro package after `/license <key>` when it is not installed yet.

The core never checks the key: it only asks the license server for the Pro build that
matches this Python and platform, sending the key as the credential (the server decides).
The archive's SHA-256 is checked, and only a single `kickagents_pro*.so` file is taken
from it, so nothing can be written outside the Pro folder.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import platform
import re
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

MODULE = re.compile(r"^kickagents_pro\.[A-Za-z0-9_.-]+\.(so|pyd)$")
MAX_SIZE = 200 * 1024 * 1024


class DownloadError(Exception):
    """Why Pro could not be downloaded (shown to the user)."""


def platform_tag():
    arch = platform.machine().lower()
    arch = {"aarch64": "arm64", "amd64": "x86_64"}.get(arch, arch)
    return f"cp{sys.version_info[0]}{sys.version_info[1]}", platform.system().lower(), arch


def installed():
    try:
        importlib.invalidate_caches()
        return importlib.util.find_spec("kickagents_pro") is not None
    except (ImportError, ValueError):
        return False


def _get(url, key, timeout=30):
    req = urllib.request.Request(url, headers={"X-License-Key": key.strip(),
                                               "User-Agent": "kickagents"})
    return urllib.request.urlopen(req, timeout=timeout)


def install(key, server, pro_dir, opener=_get):
    """Download and unpack Pro into `pro_dir`; returns the installed version."""
    if not server:
        raise DownloadError("Pro download is off (KICKAGENTS_LICENSE_SERVER is empty)")
    py, system, arch = platform_tag()
    query = urllib.parse.urlencode({"python": py, "os": system, "arch": arch})
    try:
        with opener(f"{server.rstrip('/')}/v1/updates?{query}", key) as r:
            info = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise DownloadError(f"no Pro build for Python {sys.version_info[0]}."
                                f"{sys.version_info[1]} on {system} {arch} yet") from None
        if e.code in (401, 403):
            raise DownloadError("the license server did not accept this key") from None
        raise DownloadError(f"license server error {e.code}") from None
    except (OSError, ValueError) as e:
        raise DownloadError(f"cannot reach the license server ({type(e).__name__})") from None

    os.makedirs(pro_dir, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=pro_dir) as tmp:
        archive = os.path.join(tmp, "pro.tar.gz")
        digest, size = hashlib.sha256(), 0
        try:
            with opener(server.rstrip("/") + info["url"], key) as r, open(archive, "wb") as f:
                for chunk in iter(lambda: r.read(65536), b""):
                    size += len(chunk)
                    if size > MAX_SIZE:
                        raise DownloadError("download too large")
                    digest.update(chunk)
                    f.write(chunk)
        except (OSError, KeyError) as e:
            raise DownloadError(f"download failed ({type(e).__name__})") from None
        if digest.hexdigest() != info.get("sha256"):
            raise DownloadError("download damaged (checksum mismatch)")
        with tarfile.open(archive, "r:gz") as tar:
            members = [m for m in tar.getmembers() if m.isfile() and MODULE.match(m.name)]
            if len(members) != 1:
                raise DownloadError("unexpected archive content")
            src = tar.extractfile(members[0])
            target = os.path.join(pro_dir, members[0].name)
            part = os.path.join(tmp, "module.part")
            with open(part, "wb") as out:
                out.write(src.read())
            os.chmod(part, 0o700)
            os.replace(part, target)
    if pro_dir not in sys.path:
        sys.path.insert(0, pro_dir)
    importlib.invalidate_caches()
    return info.get("version", "?")
