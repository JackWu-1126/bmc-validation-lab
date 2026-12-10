"""Redactor 和隨機密碼產生器的測試。"""
import base64
import html
import json
import unittest
from unittest import mock

from bmclab import redact
from bmclab.redact import Redactor, generate_password
from bmclab.types import Redactor as RedactorProtocol

NASTY = 'p&<"Zz9-secret'


class RedactorTest(unittest.TestCase):
    def setUp(self):
        self.r = Redactor()
        self.r.add(NASTY)

    def test_implements_protocol(self):
        self.assertIsInstance(self.r, RedactorProtocol)

    def test_plain_text(self):
        out = self.r.redact(f"login with {NASTY} now")
        self.assertNotIn(NASTY, out)
        self.assertIn("***", out)

    def test_basic_auth_base64_with_user(self):
        token = base64.b64encode(f"root:{NASTY}".encode()).decode()
        out = self.r.redact(f"Authorization: Basic {token}\nother Basic {token}")
        self.assertNotIn(token, out)

    def test_base64_token_anywhere_decoding_to_secret(self):
        for user in ("a", "root", "readonly-user"):  # 不同的對齊
            token = base64.b64encode(f"{user}:{NASTY}".encode()).decode()
            self.assertNotIn(token, self.r.redact(f"header value={token}"))
            self.assertNotIn(token.rstrip("="), self.r.redact(f"x {token.rstrip('=')} y"))

    def test_base64_of_secret_alone(self):
        token = base64.b64encode(NASTY.encode()).decode()
        self.assertNotIn(token, self.r.redact(f"v={token}"))

    def test_basic_of_unregistered_password_still_masked(self):
        token = base64.b64encode(b"someone:unknownpw").decode()
        self.assertNotIn(token, self.r.redact(f"Basic {token}"))

    def test_json_password_field_any_value(self):
        out = self.r.redact('{"UserName": "u", "Password": "not-registered", "x": 1}')
        self.assertNotIn("not-registered", out)
        self.assertEqual(json.loads(out)["Password"], "***")
        body = json.dumps({"Password": NASTY, "Other": "ok"})
        out = self.r.redact(body)
        self.assertEqual(json.loads(out), {"Password": "***", "Other": "ok"})

    def test_json_escaped_secret_outside_password_field(self):
        escaped = json.dumps({"msg": NASTY})
        self.assertNotIn(json.dumps(NASTY)[1:-1], self.r.redact(escaped))

    def test_special_chars_redacted_before_escaping(self):
        redacted = self.r.redact(f"pw={NASTY}")
        self.assertNotIn(NASTY, html.escape(redacted))
        self.assertNotIn(html.escape(NASTY), html.escape(redacted))

    def test_authorization_line_not_kept(self):
        out = self.r.redact("GET /x\nAuthorization: Bearer abcdef\nHost: h")
        self.assertNotIn("abcdef", out)
        self.assertIn("Host: h", out)

    def test_longer_secret_before_shorter_prefix(self):
        r = Redactor()
        r.add("abcd")
        r.add("abcdefgh")
        self.assertEqual(r.redact("abcdefgh"), "***")

    def test_empty_secret_ignored_and_plain_text_untouched(self):
        r = Redactor()
        r.add("")
        self.assertEqual(r.redact("Basic information about the BMC"), "Basic information about the BMC")

    def test_unrelated_base64_cursor_untouched(self):
        cursor = base64.b64encode(b"s=abc;i=1f;b=boot0;m=0;t=0;x=0").decode()
        self.assertEqual(self.r.redact(f"Id {cursor}"), f"Id {cursor}")


class GeneratePasswordTest(unittest.TestCase):
    def test_200_passwords_follow_rules(self):
        seen = set()
        for _ in range(200):
            pw = generate_password()
            seen.add(pw)
            self.assertEqual(len(pw), 16)
            classes = []
            for ch in pw:
                if ch.isupper():
                    classes.append(0)
                elif ch.islower():
                    classes.append(1)
                elif ch.isdigit():
                    classes.append(2)
                elif ch in "-_+=":
                    classes.append(3)
                else:
                    self.fail(f"非法字元 {ch!r}")
            for a, b in zip(classes, classes[1:]):
                self.assertEqual(b, (a + 1) % 4, pw)  # 四類輪流
            for cls in range(4):
                self.assertEqual(classes.count(cls), 4)
            low = pw.lower()
            for i in range(14):
                d1, d2 = ord(low[i + 1]) - ord(low[i]), ord(low[i + 2]) - ord(low[i + 1])
                self.assertFalse(d1 == d2 and d1 in (1, -1), pw)
        self.assertGreater(len(seen), 190)

    def test_uses_secrets_module(self):
        with mock.patch.object(redact.secrets, "choice", wraps=redact.secrets.choice) as c:
            generate_password()
        self.assertEqual(c.call_count, 16)
        with open(redact.__file__, encoding="utf-8") as f:
            self.assertNotIn("import random", f.read())

    def test_too_short_rejected(self):
        with self.assertRaises(ValueError):
            generate_password(4)


if __name__ == "__main__":
    unittest.main()
