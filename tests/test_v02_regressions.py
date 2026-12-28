"""Regressions found by the v0.2 adversarial review: each test failed before its fix."""
import os
import stat
import tempfile
import time
import unittest

from hcp import envelope, gitinfo, tokens
from hcp.model import Event, assistant_event
from hcp.scrub import Scrubber
from tests.test_envelope import C, U, session


class CutBeforeScrub(unittest.TestCase):
    """A fold or slice made before scrubbing can remove the "@" that ends a URL password."""

    def test_a_cut_url_password_is_still_redacted(self):
        scrub = Scrubber(home="/h")
        for text in ("https://deploy:Zq8x7Kp2x7Kp2x7Kp2…", "https://deploy:Zq8x7Kp2x7Kp2x7Kp2"):
            with self.subTest(text=text):
                out = scrub(text)
                self.assertNotIn("Zq8x7", out)
                self.assertEqual(scrub(out), out)

    def test_ports_are_not_passwords(self):
        scrub = Scrubber(home="/h")
        for text in ("see https://example.com:8080", "https://example.com:8080/x", "https://host:443…", "https://u:short"):
            self.assertEqual(scrub(text), text)

    def test_end_to_end_no_password_fragment_survives(self):
        pw = "Zq8" + "x7Kp2" * 60
        text = "I tried pushing to https://deploy:%s@git.example.com/r.git but it failed. " % pw + "More words. " * 30
        cp = envelope.build(session([U("ship it"), assistant_event(text)]), "/nonexistent")
        self.assertNotIn("x7Kp2x7Kp2", str(cp))


class FixedPoint(unittest.TestCase):
    def test_fitted_output_scrubs_to_itself(self):
        words = ["API_KEY=abc123xyz", "token: q9w8e7r6t5", "parser", "I tried the lock fix but it failed.",
                 "--password hunter2xyz", "…", "x" * 90]
        scrub = Scrubber(home=os.path.expanduser("~"))
        for n in range(40):
            text = " ".join(words[(n * 7 + i) % len(words)] for i in range(20 + n))
            events = [U(text), assistant_event(text), C("cmd " + text, False, text), Event("user", text)]
            for budget in (230, 300, 500):
                cp = envelope.build(session(events), "/nonexistent", max_tokens=budget)
                self.assertEqual(scrub.walk(cp), cp, (n, budget))
                self.assertLessEqual(tokens.count_json(cp), budget)


@unittest.skipUnless(os.name == "posix", "process groups are POSIX")
class GitTimeout(unittest.TestCase):
    def test_a_forking_git_wrapper_cannot_outlast_the_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "bin", "git")
            os.makedirs(os.path.dirname(fake))
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nsh -c 'sleep 30' &\nexec sleep 30\n")
            os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
            repo = os.path.join(d, "repo", ".git")
            os.makedirs(repo)
            with open(os.path.join(repo, "HEAD"), "w") as f:
                f.write("ref: refs/heads/main\n")
            old = os.environ["PATH"]
            os.environ["PATH"] = os.path.dirname(fake) + os.pathsep + old
            try:
                start = time.monotonic()
                gitinfo.snapshot(os.path.dirname(repo))
                self.assertLess(time.monotonic() - start, gitinfo.TIMEOUT_S + 2.0)
            finally:
                os.environ["PATH"] = old


if __name__ == "__main__":
    unittest.main()
