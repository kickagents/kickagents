import base64
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentbot import pro_download

# A throwaway RSA-2048 key used ONLY by these tests to sign fake manifests. It has nothing to
# do with the real release keys in agentbot/release_keys.py.
TEST_N = 22565805585256447613109238984685858625814305683105656037140923255630231887437048373450521389280903331571820748996478119676978908211095629924986871526452177687567421473127820252027474707285069262723436776904788205410157526879814932276717079326626417878884472162235981690621137640162834362656038662671984051353162991776578748471614063369972404081541932223137538340859760102220095889007820819222263101819237262104789589677239036486948240969723385953554722249558655293781555540477080083369177535452729243883456162631315612969787100404621996526933935923986065274734462546794908983196714996141108096094027519906437897759883
TEST_D = 984759814667034502242892160095847470433936772413784217559898080643033144606404906359285459715021797279329345898193805366070459091562529587644574096550852620450170520669935546649962275704339504270702491446781120092055640735405506909248376441920618202444567044326028161728129967054727959430493775657138324715339222563901342518235735043380597196441454771614479179739991595662544210444681292035366014807291274504130381225087453424506365384995888650787031481717758721429593306503475804127296549153817032912973960069084419565907118651299347160406102528823609949504891919386343468710558224373162384028022050916359896675873
OTHER_N = TEST_N + 2                                   # "some other key": never verifies

MOD = "kickagents_pro.cpython-39-darwin.so"


def archive(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def sign(payload, d=TEST_D, n=TEST_N):
    k = (n.bit_length() + 7) // 8
    t = pro_download.DIGEST_INFO + hashlib.sha256(payload).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


class FakeServer:
    """The license server: /v1/updates, the archive and its signed manifest (<archive>.sig)."""

    def __init__(self, blob, version="1.2.0", status=200, manifest=None, signed=True, sig_doc=None):
        self.blob, self.status, self.seen, self.version = blob, status, [], version
        py, system, arch = pro_download.platform_tag()
        self.file = f"kickagents_pro-{version}-{py}-{system}-{arch}.tar.gz"
        m = {"v": 1, "file": self.file, "sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob),
             "version": version, "python": py, "os": system, "arch": arch, "signed_at": 1}
        m.update(manifest or {})
        payload = json.dumps(m, sort_keys=True, separators=(",", ":")).encode()
        self.sig = sig_doc if sig_doc is not None else {"manifest": b64e(payload), "sig": b64e(sign(payload)),
                                                        "key": "test"}
        self.signed = signed

    def __call__(self, url, key, timeout=30):
        self.seen.append((url, key))
        if self.status != 200:
            raise urllib.error.HTTPError(url, self.status, "x", {}, None)
        if "/v1/updates" in url:
            body = json.dumps({"version": self.version, "url": f"/v1/download/{self.file}",
                               "sha256": "server-side hash, not trusted"}).encode()
        elif url.endswith(".sig"):
            if not self.signed:
                raise urllib.error.HTTPError(url, 404, "x", {}, None)
            body = json.dumps(self.sig).encode()
        else:
            body = self.blob
        return io.BytesIO(body)


class ProDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "pro")
        self.addCleanup(lambda: self.dir in sys.path and sys.path.remove(self.dir))
        keys = mock.patch.object(pro_download, "RELEASE_KEYS", {"test": TEST_N})
        keys.start()
        self.addCleanup(keys.stop)

    def install(self, srv, server="https://srv/"):
        return pro_download.install("KEY", server, self.dir, opener=srv)

    def assertRefused(self, srv, pattern, server="https://srv"):
        with self.assertRaisesRegex(pro_download.DownloadError, pattern):
            self.install(srv, server)
        self.assertFalse(os.path.exists(os.path.join(self.dir, MOD)))

    def test_installs_a_signed_build_and_records_its_version(self):
        srv = FakeServer(archive({MOD: b"binary"}))
        self.assertEqual(self.install(srv), "1.2.0")
        with open(os.path.join(self.dir, MOD), "rb") as f:
            self.assertEqual(f.read(), b"binary")
        self.assertEqual(pro_download.installed_version(self.dir), "1.2.0")
        self.assertEqual(sys.path[-1], self.dir)              # after the stdlib, never first
        py, system, arch = pro_download.platform_tag()
        self.assertIn(f"python={py}&os={system}&arch={arch}", srv.seen[0][0])
        self.assertEqual({k for _, k in srv.seen}, {"KEY"})
        self.assertTrue(srv.seen[1][0].endswith(".tar.gz.sig"))   # signature before the archive
        self.assertTrue(srv.seen[2][0].endswith(".tar.gz"))

    def test_unsigned_build_is_refused_before_download(self):
        srv = FakeServer(archive({MOD: b"binary"}), signed=False)
        self.assertRefused(srv, "no signature")
        self.assertEqual(len(srv.seen), 2)                    # the archive was never fetched

    def test_signature_by_another_key_is_refused(self):
        with mock.patch.object(pro_download, "RELEASE_KEYS", {"other": OTHER_N}):
            self.assertRefused(FakeServer(archive({MOD: b"binary"})), "not signed by kickagents")

    def test_archive_that_does_not_match_the_manifest_is_refused(self):
        srv = FakeServer(archive({MOD: b"binary"}), manifest={"sha256": "0" * 64})
        self.assertRefused(srv, "does not match the signed")

    def test_manifest_for_another_platform_or_file_is_refused(self):
        self.assertRefused(FakeServer(archive({MOD: b"b"}), manifest={"arch": "sparc"}), "different")
        self.assertRefused(FakeServer(archive({MOD: b"b"}), manifest={"file": "other.tar.gz"}), "different")

    def test_older_build_than_installed_is_refused(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, pro_download.INSTALLED), "w") as f:
            json.dump({"version": "2.0.0"}, f)
        self.assertRefused(FakeServer(archive({MOD: b"b"}), version="1.2.0"), "older than the installed")
        self.assertEqual(self.install(FakeServer(archive({MOD: b"b"}), version="2.0.1")), "2.0.1")

    def test_malformed_signature_and_missing_keys(self):
        self.assertRefused(FakeServer(archive({MOD: b"b"}), sig_doc={"manifest": "x"}), "malformed")
        with mock.patch.object(pro_download, "RELEASE_KEYS", {}):
            self.assertRefused(FakeServer(archive({MOD: b"b"})), "no release keys")

    def test_hostile_archive_writes_nothing_outside(self):
        srv = FakeServer(archive({"../evil.so": b"x", "sub/" + MOD: b"x", "run.sh": b"x"}))
        self.assertRefused(srv, "unexpected")
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.so")))
        self.assertNotIn(MOD, os.listdir(self.dir))

    def test_plain_http_is_refused_except_localhost(self):
        self.assertRefused(FakeServer(archive({MOD: b"b"})), "https", server="http://license.example.com")
        self.assertEqual(self.install(FakeServer(archive({MOD: b"b"})), server="http://127.0.0.1:8090"), "1.2.0")

    def test_server_answers_are_explained(self):
        for status, text in ((404, "no Pro build"), (403, "did not accept"),
                             (401, "did not accept"), (500, "error 500")):
            with self.assertRaisesRegex(pro_download.DownloadError, text):
                self.install(FakeServer(b"", status=status))

    def test_a_download_path_that_leaves_the_server_is_refused(self):
        class Redirecting(FakeServer):
            def __init__(self, url_value):
                super().__init__(archive({MOD: b"b"}))
                self.url_value = url_value

            def __call__(self, url, key, timeout=30):
                if "/v1/updates" in url:
                    self.seen.append((url, key))
                    return io.BytesIO(json.dumps({"url": self.url_value}).encode())
                return super().__call__(url, key, timeout)

        for bad in ("@evil.example/x.tar.gz", "//evil.example/x.tar.gz",
                    "https://evil.example/x.tar.gz", "/x\\@evil", "/a b", "", None, 7):
            srv = Redirecting(bad)
            self.assertRefused(srv, "bad download path")
            self.assertEqual(len(srv.seen), 1, bad)      # the key went nowhere else
        srv = FakeServer(archive({MOD: b"b"}))
        srv_list = mock.Mock(side_effect=lambda url, key, timeout=30:
                             io.BytesIO(b"[1, 2]") if "/v1/updates" in url else srv(url, key))
        self.assertRefused(srv_list, "bad download path")  # not an object: no TypeError

    def test_disabled_server(self):
        with self.assertRaisesRegex(pro_download.DownloadError, "off"):
            pro_download.install("KEY", "", self.dir)


class ProDownloadEdgeTests(unittest.TestCase):
    """Signature math, transport failures and partial downloads."""

    setUp = ProDownloadTests.setUp
    install = ProDownloadTests.install
    assertRefused = ProDownloadTests.assertRefused

    def doc(self, payload, sig):
        return {"manifest": b64e(payload), "sig": b64e(sig)}

    def test_signature_of_wrong_length_or_too_big_is_rejected(self):
        payload = b'{"v":1}'
        good = sign(payload)
        self.assertTrue(pro_download._signature_ok(payload, good, TEST_N))
        self.assertFalse(pro_download._signature_ok(payload, good[1:], TEST_N))
        self.assertFalse(pro_download._signature_ok(payload, b"\x00" + good, TEST_N))
        too_big = (TEST_N + 1).to_bytes(len(good), "big")      # s >= modulus
        self.assertFalse(pro_download._signature_ok(payload, too_big, TEST_N))
        self.assertFalse(pro_download._signature_ok(b'{"v":2}', good, TEST_N))  # other payload

    def test_signed_but_unusable_manifest_is_refused(self):
        keys = {"test": TEST_N}
        for payload, text in ((b"not json", "malformed"), (b"\xff\xfe", "malformed"),
                              (b"[1]", "unknown Pro manifest"), (b'{"v":2}', "unknown Pro manifest"),
                              (b'{"file":"x"}', "unknown Pro manifest")):
            with self.assertRaisesRegex(pro_download.DownloadError, text):
                pro_download.verify_manifest(self.doc(payload, sign(payload)), keys)
        for bad in ({"manifest": "!!!", "sig": "x"}, {"sig": "AA"}, {"manifest": 1, "sig": 2}, []):
            with self.assertRaisesRegex(pro_download.DownloadError, "malformed"):
                pro_download.verify_manifest(bad, keys)

    def test_any_pinned_key_may_sign(self):
        payload = b'{"v":1,"version":"1"}'
        doc = self.doc(payload, sign(payload))
        self.assertEqual(pro_download.verify_manifest(doc, {"old": OTHER_N, "new": TEST_N})["version"], "1")

    def test_version_compare_treats_garbage_as_oldest(self):
        self.assertEqual(pro_download._version_key("1.10.0"), (1, 10, 0))
        self.assertGreater(pro_download._version_key("1.10"), pro_download._version_key("1.9.9"))
        self.assertEqual(pro_download._version_key("1.x"), ())
        self.assertEqual(pro_download._version_key(None), ())

    def test_garbage_installed_version_does_not_block_an_update(self):
        os.makedirs(self.dir)
        for content in ("not json", "[1, 2]", json.dumps({"version": "dev"})):
            with open(os.path.join(self.dir, pro_download.INSTALLED), "w") as f:
                f.write(content)
            self.assertEqual(self.install(FakeServer(archive({MOD: b"b"}))), "1.2.0")

    def test_unreachable_server_and_bad_json_are_explained(self):
        def down(url, key, timeout=30):
            raise urllib.error.URLError("refused")
        with self.assertRaisesRegex(pro_download.DownloadError, "cannot reach .*URLError"):
            self.install(down)
        bad_json = mock.Mock(return_value=io.BytesIO(b"<html>"))
        with self.assertRaisesRegex(pro_download.DownloadError, "cannot reach .*JSONDecodeError"):
            self.install(bad_json)

    def test_signature_fetch_failures_download_nothing(self):
        srv = FakeServer(archive({MOD: b"b"}))

        def failing(exc):
            def opener(url, key, timeout=30):
                if url.endswith(".sig"):
                    srv.seen.append((url, key))
                    raise exc
                return srv(url, key)
            return opener

        for exc, text in ((urllib.error.HTTPError("u", 500, "x", {}, None), "error 500"),
                          (ConnectionResetError(), "cannot read the Pro signature"),
                          (TimeoutError(), "cannot read the Pro signature")):
            srv.seen.clear()
            self.assertRefused(failing(exc), text)
            self.assertFalse(any(u.endswith(".tar.gz") for u, _ in srv.seen))
        srv2 = FakeServer(archive({MOD: b"b"}))
        opener = mock.Mock(side_effect=lambda url, key, timeout=30:
                           io.BytesIO(b"garbage") if url.endswith(".sig") else srv2(url, key))
        self.assertRefused(opener, "cannot read the Pro signature")

    def test_oversized_signature_document_is_cut_and_refused(self):
        srv = FakeServer(archive({MOD: b"b"}))
        huge = json.dumps({"manifest": "A" * pro_download.MAX_SIG, "sig": "A"}).encode()
        opener = mock.Mock(side_effect=lambda url, key, timeout=30:
                           io.BytesIO(huge) if url.endswith(".sig") else srv(url, key))
        self.assertRefused(opener, "cannot read the Pro signature")

    def _install_previous(self):
        self.assertEqual(self.install(FakeServer(archive({MOD: b"old"}), version="1.0.0")), "1.0.0")

    def _assert_previous_kept(self):
        with open(os.path.join(self.dir, MOD), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(pro_download.installed_version(self.dir), "1.0.0")
        self.assertEqual(sorted(os.listdir(self.dir)), sorted([MOD, pro_download.INSTALLED]))

    def test_broken_download_leaves_the_installed_pro_untouched(self):
        self._install_previous()
        srv = FakeServer(archive({MOD: b"new"}), version="1.1.0")

        class Broken(io.BytesIO):
            def read(self, n=-1):
                if self.tell():
                    raise ConnectionResetError("peer reset")
                return super().read(4)

        opener = mock.Mock(side_effect=lambda url, key, timeout=30:
                           Broken(srv.blob) if url.endswith(".tar.gz") else srv(url, key))
        with self.assertRaisesRegex(pro_download.DownloadError, "download failed .*ConnectionResetError"):
            self.install(opener)
        self._assert_previous_kept()

    def test_truncated_download_is_refused(self):
        self._install_previous()
        srv = FakeServer(archive({MOD: b"new"}), version="1.1.0")
        opener = mock.Mock(side_effect=lambda url, key, timeout=30:
                           io.BytesIO(srv.blob[:-5]) if url.endswith(".tar.gz") else srv(url, key))
        with self.assertRaisesRegex(pro_download.DownloadError, "does not match the signed"):
            self.install(opener)
        self._assert_previous_kept()

    def test_download_bigger_than_the_limit_is_stopped(self):
        blob = archive({MOD: b"b"})
        srv = FakeServer(blob)
        with mock.patch.object(pro_download, "MAX_SIZE", len(blob) - 1):
            self.assertRefused(srv, "too large")
        self.assertEqual(os.listdir(self.dir), [])            # the temp folder is gone too

    def test_archive_with_two_modules_is_refused(self):
        other = MOD.replace("darwin", "linux")
        self.assertRefused(FakeServer(archive({MOD: b"a", other: b"b"})), "unexpected")

    def test_symlink_named_like_the_module_is_ignored(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(MOD)
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(info)
        self.assertRefused(FakeServer(buf.getvalue()), "unexpected")

    def test_reinstall_does_not_add_the_folder_to_sys_path_twice(self):
        self.install(FakeServer(archive({MOD: b"b"})))
        self.install(FakeServer(archive({MOD: b"c"}), version="1.2.1"))
        self.assertEqual(sys.path.count(self.dir), 1)

    def test_real_opener_sends_the_key_only_as_a_header(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            pro_download._get("https://srv/v1/updates", "  KEY \n", timeout=5)
        req = urlopen.call_args[0][0]
        self.assertEqual(req.get_header("X-license-key"), "KEY")
        self.assertEqual(req.get_header("User-agent"), "kickagents")
        self.assertNotIn("KEY", req.full_url)
        self.assertEqual(urlopen.call_args[1], {"timeout": 5})

    def test_installed_checks_the_import_system(self):
        with mock.patch("importlib.util.find_spec", return_value=object()):
            self.assertTrue(pro_download.installed())
        with mock.patch("importlib.util.find_spec", return_value=None):
            self.assertFalse(pro_download.installed())
        for exc in (ImportError, ValueError):
            with mock.patch("importlib.util.find_spec", side_effect=exc):
                self.assertFalse(pro_download.installed())


if __name__ == "__main__":
    unittest.main()
