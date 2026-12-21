"""Download the Pro package after `/license <key>` when it is not installed yet.

The core never checks the license key: it only asks the license server for the Pro build
that matches this Python and platform, sending the key as the credential (the server decides).

The server is not trusted with the code itself. Every build comes with a signed manifest
(`<archive>.sig`: file name, SHA-256, size, version, platform) made offline with a release
key whose public half is pinned in release_keys.py. The archive is used only if the
signature is valid and the archive matches the manifest, and never if it is older than the
Pro already installed here (rollback protection). Only HTTPS servers are used (plain HTTP
only for localhost, for tests). Only a single `kickagents_pro*.so` file is taken from the
archive, so nothing can be written outside the Pro folder.
"""

from __future__ import annotations

import base64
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

from .release_keys import RELEASE_KEYS, E

MODULE = re.compile(r"^kickagents_pro\.[A-Za-z0-9_.-]+\.(so|pyd)$")
MAX_SIZE = 200 * 1024 * 1024
MAX_SIG = 64 * 1024
INSTALLED = "installed.json"           # in the Pro folder: version of the Pro installed here
# DER prefix of a SHA-256 DigestInfo (PKCS#1 v1.5 signatures)
DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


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


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _signature_ok(payload, sig, modulus):
    """RSA PKCS#1 v1.5 / SHA-256 check with plain integers (no third-party crypto)."""
    k = (modulus.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    s = int.from_bytes(sig, "big")
    if s >= modulus:
        return False
    em = pow(s, E, modulus).to_bytes(k, "big")
    t = DIGEST_INFO + hashlib.sha256(payload).digest()
    return em == b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


def verify_manifest(doc, keys=None):
    """The manifest dict of a `.sig` document if a pinned release key signed it, else raise."""
    keys = RELEASE_KEYS if keys is None else keys
    if not keys:
        raise DownloadError("this core has no release keys, so it cannot check Pro builds")
    try:
        payload, sig = _b64d(doc["manifest"]), _b64d(doc["sig"])
    except (KeyError, TypeError, ValueError):
        raise DownloadError("the Pro signature is malformed") from None
    if not any(_signature_ok(payload, sig, n) for n in keys.values()):
        raise DownloadError("the Pro build is not signed by kickagents (refused)")
    try:
        manifest = json.loads(payload.decode())
    except ValueError:
        raise DownloadError("the Pro signature is malformed") from None
    if not isinstance(manifest, dict) or manifest.get("v") != 1:
        raise DownloadError("unknown Pro manifest format")
    return manifest


def _version_key(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


def installed_version(pro_dir):
    try:
        with open(os.path.join(pro_dir, INSTALLED), encoding="utf-8") as f:
            return json.load(f).get("version")
    except (OSError, ValueError, AttributeError):
        return None


def _check_server(server):
    u = urllib.parse.urlparse(server)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        return
    raise DownloadError("the license server must use https")


def _download_path(server, info):
    """The build's path from the /v1/updates answer, checked: an absolute path on the same
    server. Anything else (`@other.host/x`, `//other.host`, a full URL) would send the
    license key to another host, so it is refused."""
    path = info.get("url") if isinstance(info, dict) else None
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or \
            any(c in path for c in "@\\") or any(c.isspace() or ord(c) < 32 for c in path):
        raise DownloadError("the license server gave a bad download path (refused)")
    base = urllib.parse.urlparse(server.rstrip("/"))
    full = urllib.parse.urlparse(server.rstrip("/") + path)
    if (full.scheme, full.netloc) != (base.scheme, base.netloc):
        raise DownloadError("the license server gave a bad download path (refused)")
    return path


def _get(url, key, timeout=30):
    req = urllib.request.Request(url, headers={"X-License-Key": key.strip(),
                                               "User-Agent": "kickagents"})
    return urllib.request.urlopen(req, timeout=timeout)


def install(key, server, pro_dir, opener=_get):
    """Download and unpack Pro into `pro_dir`; returns the installed version."""
    if not server:
        raise DownloadError("Pro download is off (KICKAGENTS_LICENSE_SERVER is empty)")
    _check_server(server)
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

    path = _download_path(server, info)
    # the signed manifest first: nothing is downloaded or unpacked without a valid signature
    try:
        with opener(server.rstrip("/") + path + ".sig", key) as r:
            doc = json.loads(r.read(MAX_SIG + 1)[:MAX_SIG].decode())
    except urllib.error.HTTPError as e:
        raise DownloadError("the Pro build has no signature (refused)" if e.code == 404
                            else f"license server error {e.code}") from None
    except (OSError, KeyError, ValueError) as e:
        raise DownloadError(f"cannot read the Pro signature ({type(e).__name__})") from None
    manifest = verify_manifest(doc)
    expected_file = os.path.basename(urllib.parse.urlparse(path).path)
    if manifest.get("file") != expected_file or \
            (manifest.get("python"), manifest.get("os"), manifest.get("arch")) != (py, system, arch):
        raise DownloadError("the signed Pro build is for a different file or platform (refused)")
    have = installed_version(pro_dir)
    if have and _version_key(manifest.get("version")) < _version_key(have):
        raise DownloadError(f"the server offers Pro {manifest.get('version')}, older than the "
                            f"installed {have} (refused)")

    os.makedirs(pro_dir, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=pro_dir) as tmp:
        archive = os.path.join(tmp, "pro.tar.gz")
        digest, size = hashlib.sha256(), 0
        try:
            with opener(server.rstrip("/") + path, key) as r, open(archive, "wb") as f:
                for chunk in iter(lambda: r.read(65536), b""):
                    size += len(chunk)
                    if size > MAX_SIZE:
                        raise DownloadError("download too large")
                    digest.update(chunk)
                    f.write(chunk)
        except (OSError, KeyError) as e:
            raise DownloadError(f"download failed ({type(e).__name__})") from None
        if digest.hexdigest() != manifest.get("sha256") or size != manifest.get("size"):
            raise DownloadError("the download does not match the signed Pro build (refused)")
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
        state = os.path.join(tmp, "installed.part")
        with open(state, "w", encoding="utf-8") as f:
            json.dump({"version": manifest.get("version"), "file": manifest.get("file")}, f)
        os.chmod(state, 0o600)
        os.replace(state, os.path.join(pro_dir, INSTALLED))
    if pro_dir not in sys.path:
        sys.path.append(pro_dir)               # after the stdlib: Pro can never shadow it
    importlib.invalidate_caches()
    return manifest.get("version", "?")
