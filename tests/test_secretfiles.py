import dataclasses
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import agent, outputs, secretfiles  # noqa: E402
from test_e2e import cfg  # noqa: E402

TG_TOKEN = "123456789:AA" + "b" * 33
GH_TOKEN = "ghp_" + "a" * 36


def write(path, data="x", mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8", "newline": ""})) as f:
        f.write(data)


class SecretNameTests(unittest.TestCase):
    def test_secret_names(self):
        for name in (".env", ".env.local", ".env.production", "prod.env", "secrets.env",
                     "server.pem", "tls.key", "id_rsa", "id_ed25519", "credentials.json",
                     "gcp-credentials.json", "cert.p12", "cert.pfx", ".npmrc", ".netrc",
                     ".pypirc", "secrets.yaml", "store.jks", "AuthKey_ABC.p8", "SECRETS.ENV",
                     "/abs/dir/.env"):
            self.assertTrue(secretfiles.is_secret_file(name), name)

    def test_normal_names(self):
        for name in ("report.md", "app.py", "env.py", "id_rsa.pub", ".env.example",
                     ".env.sample", "keyboard.py", "credentials.py", "environment.yml",
                     "notes.txt", "key.txt", "", "data.json"):
            self.assertFalse(secretfiles.is_secret_file(name), name)


class MaskTextTests(unittest.TestCase):
    def test_env_values_masked_keys_comments_empty_kept(self):
        text = ("# database\n"
                "DB_HOST=localhost\n"
                "export API_KEY=\"abc123\"\n"
                "EMPTY=\n"
                "QUOTED_EMPTY=''\n"
                "\n"
                "PORT=5432\r\n")
        self.assertEqual(secretfiles.mask_text(text),
                         "# database\n"
                         "DB_HOST=***\n"
                         "export API_KEY=\"***\"\n"
                         "EMPTY=\n"
                         "QUOTED_EMPTY=''\n"
                         "\n"
                         "PORT=***\r\n")

    def test_json_and_yaml(self):
        text = ('{\n  "type": "service_account",\n  "port": 5432,\n  "nested": {\n'
                '    "token":"zzz"\n  },\n  "empty": ""\n}\n')
        self.assertEqual(secretfiles.mask_text(text),
                         '{\n  "type": "***",\n  "port": ***,\n  "nested": {\n'
                         '    "token":"***"\n  },\n  "empty": ""\n}\n')
        self.assertEqual(secretfiles.mask_text("db:\n  password: hunter22\n  url:\n"),
                         "db:\n  password: ***\n  url:\n")

    def test_npmrc_netrc_and_free_text(self):
        self.assertEqual(secretfiles.mask_text("//registry.npmjs.org/:_authToken=npm_abc\n"),
                         "//registry.npmjs.org/:_authToken=***\n")
        self.assertEqual(secretfiles.mask_text("machine example.com login bob password s3cret\n"),
                         "machine example.com login *** password ***\n")
        self.assertEqual(secretfiles.mask_text("just-a-raw-secret-line\n"), "***\n")

    def test_tokens_in_comments_are_masked(self):
        out = secretfiles.mask_text(f"# old: {TG_TOKEN}\n# gh {GH_TOKEN}\n")
        self.assertNotIn(TG_TOKEN, out)
        self.assertNotIn(GH_TOKEN, out)
        self.assertIn("# old:", out)


class MaskedContentTests(unittest.TestCase):
    def test_note_only_for_keys_keystores_binary(self):
        with tempfile.TemporaryDirectory() as d:
            pem = os.path.join(d, "server.pem")
            write(pem, "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n")
            cert = os.path.join(d, "tls.key")
            write(cert, "-----BEGIN CERTIFICATE-----\nMIIE\n-----END CERTIFICATE-----\n")
            p12 = os.path.join(d, "cert.p12")
            write(p12, "KEY=value\n")               # by extension, whatever is inside
            binary = os.path.join(d, ".env")
            write(binary, b"\xff\xfe\x00bin", "wb")
            for p in (pem, cert, p12, binary):
                self.assertIsNone(secretfiles.masked_content(p), p)
            self.assertIsNone(secretfiles.masked_content(os.path.join(d, "missing.env")))

    def test_text_is_masked(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            write(p, f"BOT={TG_TOKEN}\n")
            self.assertEqual(secretfiles.masked_content(p), "BOT=***\n")


class TG:
    def __init__(self):
        self.texts, self.docs = [], []

    def send(self, chat_id, text):
        self.texts.append(text)

    def send_document(self, chat_id, path, caption=""):
        with open(path, encoding="utf-8") as f:
            self.docs.append((path, f.read(), caption))
        return True


class SendNewSecretFilesTests(unittest.TestCase):
    def _run(self, files, redact=True, requested=()):
        tg = TG()
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            before, since = outputs.snapshot(d), time.time()
            for name, data, mode in files:
                write(os.path.join(d, name), data, mode)
            c = dataclasses.replace(cfg(), redact_secrets=redact, send_generated_files=True)
            agent._send_new_files(tg, c, 1, d, before, set(), since,
                                  [os.path.join(d, r) for r in requested])
            left = sorted(os.listdir(d))
        return tg, d, left

    def test_env_sent_masked_under_same_name_and_project_untouched(self):
        tg, d, left = self._run([(".env", f"TOKEN={TG_TOKEN}\n# c\n", "w"),
                                 ("report.md", "API_KEY=keep-me-plain\n", "w")])
        by_name = {os.path.basename(p): (p, body, cap) for p, body, cap in tg.docs}
        path, body, cap = by_name[".env"]
        self.assertEqual(body, "TOKEN=***\n# c\n")
        self.assertFalse(path.startswith(d))                  # temp copy, not the project
        self.assertFalse(os.path.exists(os.path.dirname(path)))   # cleaned up
        self.assertIn("masked", cap)
        self.assertEqual(by_name["report.md"][1], "API_KEY=keep-me-plain\n")  # normal file as is
        self.assertEqual(by_name["report.md"][0], os.path.join(d, "report.md"))
        self.assertEqual(left, [".env", "report.md"])          # no masked copy left behind

    def test_private_key_gets_a_note_only(self):
        tg, _, _ = self._run([("id_rsa", "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", "w")])
        self.assertEqual(tg.docs, [])
        self.assertTrue(any(t.startswith("🔒 id_rsa created (secret file, not sent)")
                            for t in tg.texts))

    def test_masking_off_sends_the_file_as_is(self):
        tg, d, _ = self._run([(".env", "A=b\n", "w")], redact=False)
        self.assertEqual(tg.docs[0][:2], (os.path.join(d, ".env"), "A=b\n"))

    def test_requested_file_is_masked_too(self):
        tg, d, _ = self._run([(".env", "A=b\n", "w")], requested=[".env"])
        self.assertEqual([body for _, body, _ in tg.docs], ["A=***\n"])

    def test_requested_file_as_is_when_masking_off(self):
        tg, d, _ = self._run([(".env", "A=b\n", "w")], redact=False, requested=[".env"])
        self.assertEqual([body for _, body, _ in tg.docs], ["A=b\n"])


if __name__ == "__main__":
    unittest.main()
