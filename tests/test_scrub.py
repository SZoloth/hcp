import unittest

from hcp.scrub import RULES, Scrubber

JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\nVTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u\n-----END RSA PRIVATE KEY-----"

# (rule name, text holding one planted secret, the planted part that must not survive)
LEAKS = [
    ("anthropic_key", "key sk-ant-api03-" + "A" * 40 + " end", "sk-ant-api03-"),
    ("openai_key", "OPENAI sk-" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5z7A9bC1d" + " end", "aB3dE5fG7hI9"),
    ("openai_key", "sk-proj-" + "Ab1_Cd2-Ef3" * 6, "Ab1_Cd2-Ef3"),
    ("google_key", "gemini AIza" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY" + " end", "AIzaSyD"),
    ("github_token", "ghp_" + "b" * 36, "ghp_"),
    ("github_token", "token gho_" + "c1" * 18, "gho_"),
    ("github_token", "ghu_" + "d" * 36 + " ghs_" + "e" * 36 + " ghr_" + "f" * 36, "ghu_"),
    ("github_token", "github_pat_" + "11ABCDEFG0" + "x" * 50, "github_pat_"),
    ("aws_access_key", "id AKIA" + "IOSFODNN7EXAMPLE" + " end", "AKIAIOSFODNN7EXAMPLE"),
    ("aws_access_key", "ASIA" + "ZZZZZZZZZZZZZZZZ", "ASIAZZZZ"),
    ("aws_secret", "aws_secret_access_key=" + "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("slack_token", "xoxb-" + "123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx", "xoxb-"),
    ("slack_token", "xoxp-" + "123456789012-abcdefghijkl", "xoxp-"),
    ("bearer", "Authorization: Bearer " + "abcDEF1234567890abcDEF1234567890", "abcDEF1234567890"),
    ("bearer", "Authorization: Bearer " + JWT, JWT[:30]),
    ("jwt", "cookie=" + JWT + "; path=/", JWT[:30]),
    ("private_key", "before " + PEM + " after", "MIIEowIBAAKCAQEAu1SU"),
    ("private_key", "-----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ", "b3BlbnNzaC1rZXk"),
    ("url_password", "postgres://app:hunter2hunter2@db.internal:5432/prod", "hunter2hunter2"),
    ("url_password", "redis://:s3cr3tpass@cache:6379", "s3cr3tpass"),
    ("email", "mail jane.doe+work@example.co.uk about it", "jane.doe"),
    ("email", "From: bob@corp.example.com.", "bob@corp"),
    ("secret", "export FOO_API_KEY=abc123def456ghi", "abc123def456ghi"),
    ("secret", 'config {"password": "correct-horse-9"}', "correct-horse-9"),
    ("secret", "client_secret: Zm9vYmFyYmF6MTIz", "Zm9vYmFyYmF6MTIz"),
    ("secret", 'esc \\"auth_token\\": \\"tok_live_51Habcdef\\"', "tok_live_51Habcdef"),
    ("secret", "DB_PASSWORD='p@ssw0rd!'", "p@ssw0rd"),
]

# Text that looks a little like a secret but is ordinary and must come through byte for byte.
CLEAN = [
    "Refactor the parser and add retry logic around the sync client.",
    "commit 9fceb02d0ae598e95dc970b74767f19372d61af8 on main",
    "short sha a3f9c21b7d04 and 7 chars c638ecd",
    "uuid 123e4567-e89b-12d3-a456-426614174000 is the session",
    "edit src/hcp/scrub.py and tests/test_scrub.py",
    "path /opt/homebrew/bin/python3 and ./relative/dir/file.txt and https://example.com/home/page",
    "the risk-assessment-framework-document and a disk-usage-monitoring-service",
    "task-runner-configuration-manager-service is a slug",
    "max_tokens: 450 and context_tokens=182000 and tokens=123456",
    "password: required, token: optional, secret: none",
    "api_key=$OPENAI_API_KEY and token=${GITHUB_TOKEN} and secret=<your-secret>",
    "token = tokenizer.next() and password = get_password()",
    "the bearer of bad news, Bearer authentication-mechanism",
    "Authorization header is missing",
    "git@github.com:org/repo.git and ssh://git@host/repo and http://localhost:3000/a@b",
    "user@host and @types/node and lodash@4.17.21 and pkg@1.2.3 and @decorator",
    "git@github.com:org/repo.git and git clone git@gitlab.com:team/app.git",
    "AKIA is a prefix, and AKIAshort",
    "eyJ is how base64 JSON starts",
    "sk-learn and sk-ant and ask-me-anything-about-everything",
    "-----BEGIN is how a PEM block starts",
    "ghp is short and ghp_short",
    "~/projects/hcp and ~ and /Users and /home",
    "{\"recent_intents\":[\"fix it\"],\"next_action\":\"Continue: ship\"}",
]


class Leaks(unittest.TestCase):
    def test_every_pattern_redacts_its_planted_secret(self):
        for name, text, planted in LEAKS:
            with self.subTest(name=name, text=text[:40]):
                s = Scrubber()
                out = s(text)
                self.assertNotIn(planted, out)
                self.assertIn("[REDACTED:%s]" % name, out)
                self.assertGreaterEqual(s.count, 1)

    def test_every_rule_name_is_covered_by_a_leak(self):
        covered = {name for name, _, _ in LEAKS} | {"home", "home_win"}
        self.assertEqual({r.name for r in RULES} - covered, set())

    def test_context_around_a_secret_survives(self):
        out = Scrubber()("run curl -H 'Authorization: Bearer abcDEF1234567890abcDEF1234567890' https://api.example.com now")
        self.assertEqual(out, "run curl -H 'Authorization: Bearer [REDACTED:bearer]' https://api.example.com now")
        out = Scrubber()("postgres://app:hunter2hunter2@db.internal:5432/prod")
        self.assertEqual(out, "postgres://app:[REDACTED:url_password]@db.internal:5432/prod")
        out = Scrubber()('{"password": "correct-horse-9", "user": "bob"}')
        self.assertEqual(out, '{"password": "[REDACTED:secret]", "user": "bob"}')

    def test_each_match_counts_once(self):
        s = Scrubber()
        s("a sk-ant-api03-" + "A" * 40 + " b ghp_" + "b" * 36 + " c AKIA" + "Q" * 16)
        self.assertEqual(s.count, 3)
        s("clean text")
        self.assertEqual(s.count, 3)

    def test_unterminated_pem_redacts_to_the_end(self):
        out = Scrubber()("see -----BEGIN PRIVATE KEY----- MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7")
        self.assertEqual(out, "see [REDACTED:private_key]")


class Folded(unittest.TestCase):
    def test_key_wrapped_across_lines(self):
        text = "token sk-ant-api03-" + "A" * 20 + "\n  " + "B1" * 10 + "\nnext line of prose"
        out = Scrubber()(text)
        self.assertNotIn("AAAA", out)
        self.assertNotIn("B1B1", out)
        self.assertTrue(out.endswith("\nnext line of prose"))

    def test_key_folded_to_one_line_by_whitespace_collapse(self):
        text = "see ghp_" + "a1" * 12 + " " + "Zx9" * 6 + " for details"
        out = Scrubber()(text)
        self.assertNotIn("a1a1", out)
        self.assertNotIn("Zx9Zx9", out)
        self.assertEqual(out, "see [REDACTED:github_token] for details")

    def test_following_words_are_not_swallowed(self):
        out = Scrubber()("key sk-ant-api03-" + "A" * 30 + " then run the tests")
        self.assertEqual(out, "key [REDACTED:anthropic_key] then run the tests")

    def test_two_adjacent_keys_both_redacted(self):
        s = Scrubber()
        out = s("sk-ant-api03-" + "A" * 30 + " ghp_" + "b" * 36)
        self.assertEqual(out, "[REDACTED:anthropic_key] [REDACTED:github_token]")
        self.assertEqual(s.count, 2)

    def test_key_cut_by_truncation_is_still_caught(self):
        out = Scrubber()("leaked sk-ant-api03-AAAAAAAA…")
        self.assertNotIn("sk-ant", out)


class Homes(unittest.TestCase):
    def test_user_dirs_become_tilde(self):
        s = Scrubber()
        self.assertEqual(s("/Users/alice/secret-project/x.py"), "~/secret-project/x.py")
        self.assertEqual(s("/home/bob/.config/x"), "~/.config/x")
        self.assertEqual(s("C:\\Users\\Carol\\proj\\x.py"), "~/proj\\x.py")
        self.assertEqual(s("C:\\\\Users\\\\Carol\\\\x"), "~/x")
        self.assertEqual(s("cd /Users/alice && ls /home/bob"), "cd ~ && ls ~")
        self.assertEqual(s.count, 6)

    def test_actual_home_becomes_tilde_wherever_it_lives(self):
        s = Scrubber(home="/data/teams/zed")
        self.assertEqual(s("/data/teams/zed/proj/a.py and /data/teams/zed"), "~/proj/a.py and ~")
        self.assertEqual(s("/data/teams/zedd/x"), "/data/teams/zedd/x")

    def test_home_with_trailing_slash_and_degenerate_homes(self):
        self.assertEqual(Scrubber(home="/root/")("/root/x"), "~/x")
        for home in ("", "/", None, "~"):
            self.assertEqual(Scrubber(home=home)("/opt/x"), "/opt/x")

    def test_urls_with_a_home_segment_are_left_alone(self):
        text = "https://example.com/home/page and https://x.io/Users/list"
        self.assertEqual(Scrubber()(text), text)


class Properties(unittest.TestCase):
    def test_no_false_positives(self):
        for text in CLEAN:
            with self.subTest(text=text[:50]):
                s = Scrubber()
                self.assertEqual(s(text), text)
                self.assertEqual(s.count, 0)

    def test_idempotent(self):
        corpus = [t for _, t, _ in LEAKS] + CLEAN + ["/Users/alice/x sk-ant-api03-" + "A" * 40 + "\nB1B1B1B1B1B1B1B1B1"]
        for text in corpus:
            with self.subTest(text=text[:50]):
                once = Scrubber(home="/Users/alice")(text)
                again = Scrubber(home="/Users/alice")
                self.assertEqual(again(once), once)
                self.assertEqual(again.count, 0)

    def test_deterministic(self):
        text = " ".join(t for _, t, _ in LEAKS)
        self.assertEqual(Scrubber()(text), Scrubber()(text))

    def test_empty_and_long_input(self):
        s = Scrubber()
        self.assertEqual(s(""), "")
        blob = "ab12" * 50000
        self.assertEqual(s(blob), blob)
        self.assertEqual(s.count, 0)


class Walk(unittest.TestCase):
    def test_walk_scrubs_values_not_keys_and_copies(self):
        secret = "ghp_" + "b" * 36
        src = {secret: [secret, {"k": "/Users/alice/x", "n": 3, "ok": True, "none": None}], "t": (secret,)}
        s = Scrubber()
        out = s.walk(src)
        self.assertEqual(out, {secret: ["[REDACTED:github_token]", {"k": "~/x", "n": 3, "ok": True, "none": None}],
                               "t": ["[REDACTED:github_token]"]})
        self.assertEqual(src[secret][0], secret)
        self.assertEqual(s.count, 3)
        self.assertIsNot(out[secret], src[secret])


if __name__ == "__main__":
    unittest.main()
