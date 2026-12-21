"""Regressions found by the v0.2 adversarial review: each test failed before its fix."""
import os
import stat
import tempfile
import time
import unittest

from hcp import envelope, gitinfo, prose, tokens
from hcp.model import Event, assistant_event
from hcp.scrub import Scrubber
from tests.test_envelope import A, C, U, X, session


def build(events, **kw):
    return envelope.expand(envelope.build(session(events), "/nonexistent", **kw))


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


class ProseFalsePositives(unittest.TestCase):
    def test_success_and_routine_cleanup_are_not_dead_ends(self):
        for text in ("I tried the patch and it fixed the failing test.",
                     "I tried pinning the version and now there are no failures.",
                     "We tried the new parser and all tests pass, including the failover suite.",
                     "I dropped the unused import because nothing used it."):
            with self.subTest(text=text):
                self.assertEqual(prose.notes(text), [])

    def test_work_is_bounded_on_hostile_text(self):
        for text in ("I tried " * 20000, " " * 100000, "we reverted " * 10000):
            start = time.perf_counter()
            prose.notes(text)
            self.assertLess(time.perf_counter() - start, 1.0)

    def test_a_plain_later_sentence_resolves_a_suspicion(self):
        events = [U("go"), A("I suspect a race in the session cache loader."),
                  A("Confirmed: the session cache loader race was it, and the lock fixed it.")]
        self.assertEqual(build(events)["open_blockers"], [])


class Resolution(unittest.TestCase):
    def test_a_different_quoted_command_does_not_resolve_a_failure(self):
        events = [U("migrate"), C('psql -c "ALTER TABLE t ADD c int"', False, "ERROR: permission denied"),
                  C('psql -c "SELECT 1"', True)]
        self.assertEqual(len(build(events)["open_blockers"]), 1)

    def test_a_commit_message_still_does_not_matter(self):
        events = [U("commit"), C('git commit -am "first try"', False, "ruff failed"), C('git commit -am "second"', True)]
        self.assertEqual(build(events)["open_blockers"], [])

    def test_a_line_number_429_is_not_a_rate_limit(self):
        events = [U("go"), X("TypeError: Cannot read properties of undefined at src/app.js:429:12")]
        self.assertEqual(len(build(events)["open_blockers"]), 1)

    def test_a_missing_file_is_not_a_typo(self):
        events = [U("go"), C("cp build/app.js dist/", False, "cp: build/app.js: No such file or directory"),
                  C("mv build/app.js dist/", True)]
        self.assertEqual(len(build(events)["open_blockers"]), 1)

    def test_a_bare_exit_status_borrows_the_earlier_reason(self):
        events = [U("go"), C("make test", False, "AssertionError: 3 != 4"), C("make test", False, "exited with 2")]
        self.assertIn("AssertionError", build(events)["open_blockers"][0])

    def test_next_js_is_not_a_forward_marker(self):
        self.assertEqual(build([U("upgrade the framework"), A("Upgraded to next.js 15.")])["next_action"],
                         "Continue: upgrade the framework")


class FixedPoint(unittest.TestCase):
    def test_a_cut_never_strands_a_secret_lead_in(self):
        self.assertEqual(envelope._cut_text("x API_KEY=[REDACTED:secret] rest of it", 12, False), "x…")
        self.assertEqual(envelope._cut_text("[REDACTED:a]…KEY=[REDACTED:secret] tail", 20, False), "[REDACTED:a]…")

    def test_fitted_output_scrubs_to_itself(self):
        words = ["API_KEY=abc123xyz", "token: q9w8e7r6t5", "parser", "I tried the lock fix but it failed.",
                 "--password hunter2xyz", "…", "x" * 90]
        scrub = Scrubber(home=os.path.expanduser("~"))
        for n in range(40):
            text = " ".join(words[(n * 7 + i) % len(words)] for i in range(20 + n))
            events = [U(text), assistant_event(text), C("cmd " + text, False, text), Event("user", text)]
            for budget in (230, 300, 450):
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
