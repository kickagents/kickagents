import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbot import branding  # noqa: E402

TOKEN = "123456:AAsecretTOKENvalue"


class FakeApi:
    """Records Bot API requests; answers ok unless the method is in `fail`."""

    def __init__(self, fail=(), http_error=()):
        self.calls = []
        self.fail = set(fail)
        self.http_error = set(http_error)

    def __call__(self, req, timeout=None):
        method = req.full_url.rsplit("/", 1)[1]
        self.calls.append((method, req.full_url, req.data, req.headers))
        if method in self.http_error:
            body = io.BytesIO(json.dumps({"ok": False, "description": "Not Found"}).encode())
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, body)
        ok = method not in self.fail
        return io.BytesIO(json.dumps({"ok": ok, "description": f"bad {TOKEN}"}).encode())

    def methods(self):
        return [c[0] for c in self.calls]


class BrandingTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.avatar = os.path.join(d, "a.jpg")
        with open(self.avatar, "wb") as f:
            f.write(b"\xff\xd8JPEGDATA")

    def test_applies_all_steps(self):
        api = FakeApi()
        steps = branding.apply(TOKEN + "\n", avatar_path=self.avatar, urlopen=api)
        self.assertEqual(api.methods(), ["setMyProfilePhoto", "setMyDescription",
                                         "setMyShortDescription", "setMyCommands", "setMyName"])
        self.assertTrue(all(ok for _, ok, _ in steps))
        self.assertTrue(api.calls[0][1].startswith(branding.api_prefix() + TOKEN + "/"))

    def test_api_base_override_reaches_branding_calls(self):
        api = FakeApi()
        with mock.patch.dict(os.environ, {"TG_AGENT_API_BASE": "http://127.0.0.1:9/"}):
            branding.apply(TOKEN, avatar_path=self.avatar, urlopen=api)
        self.assertTrue(api.calls[0][1].startswith("http://127.0.0.1:9/bot" + TOKEN + "/"))
        with mock.patch.dict(os.environ, {"TG_AGENT_API_BASE": ""}):
            self.assertEqual(branding.api_prefix(), "https://api.telegram.org/bot")

    def test_renames_by_default(self):
        api = FakeApi()
        branding.apply(TOKEN, avatar_path=self.avatar, urlopen=api)
        self.assertEqual(api.methods()[-1], "setMyName")
        self.assertIn(b'name="name"\r\n\r\nkickagents', api.calls[-1][2])

    def test_rename_can_be_turned_off(self):
        api = FakeApi()
        branding.apply(TOKEN, rename=False, avatar_path=self.avatar, urlopen=api)
        self.assertNotIn("setMyName", api.methods())

    def test_photo_is_multipart_static_attach(self):
        api = FakeApi()
        branding.apply(TOKEN, avatar_path=self.avatar, urlopen=api)
        _, _, body, headers = api.calls[0]
        self.assertIn("multipart/form-data; boundary=", headers["Content-type"])
        self.assertIn(b'{"type": "static", "photo": "attach://avatar"}', body)
        self.assertIn(b'name="avatar"; filename="avatar.jpg"\r\nContent-Type: image/jpeg', body)
        self.assertIn(b"\xff\xd8JPEGDATA", body)

    def test_failures_are_warnings_and_never_leak_the_token(self):
        api = FakeApi(fail={"setMyDescription"}, http_error={"setMyProfilePhoto"})
        steps = dict((s, (ok, m)) for s, ok, m in
                     branding.apply(TOKEN, avatar_path=self.avatar, urlopen=api))
        self.assertEqual(len(api.calls), 5)          # later steps still ran
        self.assertFalse(steps["avatar"][0])
        self.assertIn("404", steps["avatar"][1])
        self.assertFalse(steps["description"][0])
        self.assertTrue(steps["about"][0])
        for ok, message in steps.values():
            self.assertNotIn(TOKEN, message)

    def test_missing_avatar_skips_that_step_only(self):
        api = FakeApi()
        steps = branding.apply(TOKEN, avatar_path=self.avatar + ".missing", urlopen=api)
        self.assertFalse(steps[0][1])
        self.assertNotIn("setMyProfilePhoto", api.methods())
        self.assertEqual(len(api.calls), 4)

    def test_texts_fit_telegram_limits(self):
        self.assertLessEqual(len(branding.DESCRIPTION), 512)
        self.assertLessEqual(len(branding.SHORT_DESCRIPTION), 120)
        self.assertLessEqual(len(branding.BOT_NAME), 64)
        cmds = branding.default_commands()
        self.assertTrue(cmds)
        self.assertNotIn("model", [c["command"] for c in cmds])   # Pro-only stays out
        for c in cmds:
            self.assertLessEqual(len(c["command"]), 32)
            self.assertLessEqual(len(c["description"]), 256)

    def test_branding_does_not_use_the_telegram_trademark(self):
        # Telegram's bot rules: a bot's name, description and branding must not include
        # Telegram trademarks. Plain sentences elsewhere may still say it runs in Telegram.
        texts = [branding.BOT_NAME, branding.DESCRIPTION, branding.SHORT_DESCRIPTION]
        texts += [c["description"] for c in branding.default_commands()]
        for t in texts:
            self.assertNotIn("telegram", t.lower(), t)

    def test_shipped_avatar_is_a_jpeg(self):
        with open(branding.AVATAR_PATH, "rb") as f:
            self.assertEqual(f.read(3), b"\xff\xd8\xff")

    def test_helper_rejects_unknown_flags(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "setup_helper.py"),
                            "brand", "--rename"], input="", capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
