import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentbot import pro_download  # noqa: E402


def archive(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeServer:
    """Answers /v1/updates and the download URL like the license server does."""

    def __init__(self, blob, sha=None, status=200):
        self.blob, self.status, self.seen = blob, status, []
        self.sha = sha or hashlib.sha256(blob).hexdigest()

    def __call__(self, url, key, timeout=30):
        self.seen.append((url, key))
        if self.status != 200:
            raise urllib.error.HTTPError(url, self.status, "x", {}, None)
        if "/v1/updates" in url:
            body = json.dumps({"version": "1.2.0", "url": "/v1/download/p.tar.gz",
                               "sha256": self.sha}).encode()
        else:
            body = self.blob
        return io.BytesIO(body)


MOD = "kickagents_pro.cpython-39-darwin.so"


class ProDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "pro")
        self.addCleanup(lambda: self.dir in sys.path and sys.path.remove(self.dir))

    def test_installs_the_module_and_sends_the_key_and_platform(self):
        srv = FakeServer(archive({MOD: b"binary"}))
        self.assertEqual(pro_download.install("KEY", "https://srv/", self.dir, opener=srv),
                         "1.2.0")
        with open(os.path.join(self.dir, MOD), "rb") as f:
            self.assertEqual(f.read(), b"binary")
        self.assertIn(self.dir, sys.path)
        py, system, arch = pro_download.platform_tag()
        self.assertIn(f"python={py}&os={system}&arch={arch}", srv.seen[0][0])
        self.assertEqual({k for _, k in srv.seen}, {"KEY"})
        self.assertEqual(srv.seen[1][0], "https://srv/v1/download/p.tar.gz")

    def test_checksum_mismatch_installs_nothing(self):
        srv = FakeServer(archive({MOD: b"binary"}), sha="0" * 64)
        with self.assertRaisesRegex(pro_download.DownloadError, "checksum"):
            pro_download.install("KEY", "https://srv", self.dir, opener=srv)
        self.assertFalse(os.path.exists(os.path.join(self.dir, MOD)))

    def test_hostile_archive_writes_nothing_outside(self):
        srv = FakeServer(archive({"../evil.so": b"x", "sub/" + MOD: b"x", "run.sh": b"x"}))
        with self.assertRaisesRegex(pro_download.DownloadError, "unexpected"):
            pro_download.install("KEY", "https://srv", self.dir, opener=srv)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.so")))
        self.assertEqual(os.listdir(self.dir), [])

    def test_server_answers_are_explained(self):
        for status, text in ((404, "no Pro build"), (403, "did not accept"),
                             (401, "did not accept"), (500, "error 500")):
            with self.assertRaisesRegex(pro_download.DownloadError, text):
                pro_download.install("KEY", "https://srv", self.dir,
                                     opener=FakeServer(b"", status=status))

    def test_disabled_server(self):
        with self.assertRaisesRegex(pro_download.DownloadError, "off"):
            pro_download.install("KEY", "", self.dir)


if __name__ == "__main__":
    unittest.main()
