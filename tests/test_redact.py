import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbot import redact, telegram

R = redact.redact


class RedactTests(unittest.TestCase):
    def assertHidden(self, text, secret):
        out = R(text)
        self.assertNotIn(secret, out)
        self.assertIn(redact.HIDDEN, out)
        return out

    def test_known_token_formats(self):
        for secret in [
            "sk-ant-oat01-" + "a1B2" * 10,
            "sk-proj-" + "Zx9_" * 8,
            "ghp_" + "A1b2" * 9,
            "github_pat_" + "11AB" * 10,
            "glpat-" + "abCD12" * 4,
            "AKIAIOSFODNN7EXAMPLE",
            "xoxb-1234567890-abcdefghij",
            "AIza" + "S" * 35,
            "123456789:AA" + "h" * 33,
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
        ]:
            with self.subTest(secret=secret[:10]):
                self.assertHidden(f"here: {secret} end", secret)

    def test_prefix_kept_for_recognition(self):
        self.assertIn("sk-a" + redact.HIDDEN, R("key sk-ant-api03-" + "x" * 40))

    def test_env_style_assignments(self):
        out = self.assertHidden('DB_PASSWORD="hunter2hunter2"', "hunter2hunter2")
        self.assertTrue(out.startswith('DB_PASSWORD="'))
        self.assertHidden("export STRIPE_SECRET=abcdefgh12345", "abcdefgh12345")
        self.assertHidden('{"api_key": "qwertyuiop123"}', "qwertyuiop123")

    def test_private_key_block(self):
        block = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk=\n-----END OPENSSH PRIVATE KEY-----"
        out = R("key:\n" + block + "\ndone")
        self.assertNotIn("b3BlbnNzaC1rZXk", out)
        self.assertIn("[private key hidden]", out)
        self.assertIn("done", out)

    def test_bearer_and_url_password(self):
        self.assertHidden("Authorization: Bearer abcdef0123456789abcdef", "abcdef0123456789abcdef")
        out = self.assertHidden("postgres://app:s3cretpw@db:5432/x", "s3cretpw")
        self.assertIn("postgres://app:", out)
        self.assertIn("@db:5432/x", out)

    def test_bot_token_inside_a_bot_api_url(self):
        token = "123456789:AA" + "h" * 33
        out = R(f"<urlopen error> https://api.telegram.org/bot{token}/getMe")
        self.assertNotIn(token, out)
        self.assertIn("/bot1234[hidden]/getMe", out)

    def test_ordinary_text_untouched(self):
        for text in [
            "build 12345678901234:AA" + "h" * 33,          # a longer number is not a bot id
            "max_tokens: 4096", "context 12,345 tokens", "Edited src/auth/token_store.py",
            "the password field is required", "def get_token(self):", "https://example.com/a:b",
            "<b>token</b>: none", "",
        ]:
            with self.subTest(text=text):
                self.assertEqual(R(text), text)


    def test_masking_twice_changes_nothing_more(self):
        for text in ("TOKEN=abcdefgh1234", "Bearer abcdefghijklmnop1234", "postgres://u:hunter22@db/x",
                     "key sk-ant-" + "a" * 30, "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"):
            with self.subTest(text=text):
                once = R(text)
                self.assertNotEqual(once, text)
                self.assertEqual(R(once), once)

    def test_short_secrets_keep_no_prefix(self):
        self.assertEqual(R("password=abcdefg1"), "password=[hidden]")
        self.assertEqual(R("password=abcdefghijk1"), "password=abcd[hidden]")

    def test_values_too_short_or_without_letters_stay(self):
        for text in ("password=abc", "token: 12345678901", "pwd=\"\"", "secret = 1234-5678-90"):
            with self.subTest(text=text):
                self.assertEqual(R(text), text)

    def test_quoted_values_keep_their_quotes(self):
        self.assertEqual(R('{"api_key": "abcdefghijklmnop"}'), '{"api_key": "abcd[hidden]"}')
        self.assertEqual(R("SECRET='abcdefghijklmnop'"), "SECRET='abcd[hidden]'")

    def test_unterminated_private_key_is_hidden_to_the_end(self):
        out = R("look:\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA\nmore")
        self.assertEqual(out, "look:\n[private key hidden]")

    def test_every_secret_on_a_line_is_masked(self):
        a, b = "ghp_" + "A" * 36, "glpat-" + "b" * 20
        out = R(f"{a} and {b} and TOKEN=zzzzzzzzzzzz")
        for secret in (a, b, "zzzzzzzzzzzz"):
            self.assertNotIn(secret, out)
        self.assertEqual(out.count(redact.HIDDEN), 3)

    def test_url_password_with_odd_characters(self):
        out = R("redis://default:p%40ss!word#x@cache:6379/0")
        self.assertNotIn("p%40ss", out)
        self.assertIn("redis://default:[hidden]@cache:6379/0", out)

    def test_none_and_empty_pass_through(self):
        self.assertIsNone(R(None))
        self.assertEqual(R(""), "")

class TransportRedactionTests(unittest.TestCase):
    def make(self, enabled=True):
        cfg = types.SimpleNamespace(api="https://x/", bot_token="t", redact_secrets=enabled)
        return telegram.Telegram(cfg)

    def test_outgoing_text_and_caption_masked(self):
        tg = self.make()
        sent = []
        with mock.patch("urllib.request.urlopen") as op:
            op.side_effect = lambda req, timeout=0: (sent.append(req.data), _Resp())[1]
            tg.call("sendMessage", {"chat_id": 1, "text": "TOKEN=abcdefgh1234"})
            tg.call("editMessageText", {"chat_id": 1, "message_id": 2,
                                        "text": "ghp_" + "a" * 36})
        self.assertNotIn(b"abcdefgh1234", sent[0])
        self.assertNotIn(b"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", sent[1])

    def test_long_secret_split_across_messages_is_masked(self):
        # a private key longer than one Telegram message: every chunk must be clean
        body = "\n".join("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo" + str(i).zfill(4) for i in range(160))
        text = "here:\n```\n-----BEGIN RSA PRIVATE KEY-----\n" + body + \
               "\n-----END RSA PRIVATE KEY-----\n```\ndone"
        self.assertGreater(len(text), 5000)
        tg = self.make()
        sent = []
        with mock.patch("urllib.request.urlopen") as op:
            op.side_effect = lambda req, timeout=0: (sent.append(req.data), _Resp())[1]
            tg.send(1, text)
        self.assertTrue(sent)
        self.assertFalse([d for d in sent if b"QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo" in d])
        self.assertTrue(any(b"done" in d for d in sent))

    def test_can_be_turned_off(self):
        tg = self.make(enabled=False)
        self.assertEqual(tg._safe("TOKEN=abcdefgh1234"), "TOKEN=abcdefgh1234")


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return b'{"ok": true}'


if __name__ == "__main__":
    unittest.main()
