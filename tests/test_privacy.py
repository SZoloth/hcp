"""The privacy setting (SPEC 4.3): personal details are optional, secrets are not. Every detail here is invented."""
from __future__ import annotations

import json
import unittest

from hcp import tokens
from hcp.scrub import PERSONAL, Scrubber, privacy
from hcp.validate import errors
from tests.test_names_cli import NamesCase
from tests.test_scrub import LEAKS

KEY = "sk-ant-api03-" + "Ab1" * 12
ASK = "Email dana.whitfield@example.com or call 303-555-0142. The key is %s in /Users/alice/app." % KEY
FORMATS = (["checkpoint", "claude_code"], ["checkpoint", "claude_code", "--format", "md"],
           ["checkpoint", "claude_code", "--max-tokens", "220"],
           *(["handoff", "claude_code", "--to", "codex", "--format", f] for f in ("prompt", "json", "cmd")))


class Privacy(NamesCase):
    def setUp(self):
        super().setUp()
        self.say("user", ASK)

    def out(self, *args, code=0, **env):
        r = self.hcp(*args, **env)
        self.assertEqual(r.returncode, code, r.stderr)
        return r.stdout.decode("utf-8")

    def test_off_keeps_personal_details_and_still_hides_secrets(self):
        for how in ({"args": ["--privacy", "off"]}, {"env": {"HCP_PRIVACY": "off"}}):
            with self.subTest(how=how):
                out = self.out("checkpoint", "claude_code", *how.get("args", []), **how.get("env", {}))
                self.assertIn("dana.whitfield@example.com", out)
                self.assertIn("303-555-0142", out)
        for call in FORMATS:
            with self.subTest(call=call):
                out = self.out(*call, "--privacy", "off")
                self.assertNotIn(KEY[:20], out)
                self.assertNotIn("alice", out)

    def test_off_is_the_default(self):
        for call in FORMATS:
            with self.subTest(call=call):
                out = self.out(*call)
                self.assertEqual(out, self.out(*call, "--privacy", "off"))
                self.assertEqual(out, self.out(*call, HCP_PRIVACY=""))
        self.assertEqual(json.loads(self.out("checkpoint", "claude_code"))["privacy"], "off")

    def test_on_hides_personal_details_in_every_format(self):
        for call in FORMATS:
            with self.subTest(call=call):
                out = self.out(*call, "--privacy", "on")
                self.assertNotIn("555-0142", out)
                self.assertNotIn("@example.com", out)
                self.assertNotIn(KEY[:20], out)
        self.assertNotIn("privacy", json.loads(self.out("checkpoint", "claude_code", "--privacy", "on")))

    def test_the_calls_after_the_last_message_follow_the_setting(self):
        for args, output, failed in (({"command": "x", "description": ASK}, "", False), ({"command": "make"}, "Error: " + ASK, True), ({"command": "make"}, ASK[:70], False)):
            self.call("Bash", args, output, failed)
            on, off = (json.loads(self.out("checkpoint", "claude_code", "--privacy", p))["after_last_message"][-1] for p in ("on", "off"))
            self.assertIn("dana.whitfield@example.com", off)
            self.assertNotIn("@example.com", on)
            self.assertNotIn("555-0142", on)
            self.assertNotIn(KEY[:20], on + off)

    def test_a_list_of_names_turns_it_on(self):
        for how in ({"args": ["--names", str(self.list)]}, {"env": {"HCP_NAMES": str(self.list)}}):
            with self.subTest(how=how):
                out = self.out("checkpoint", "claude_code", *how.get("args", []), **how.get("env", {}))
                for text in ("555-0142", "@example.com", "Whitfield", "whitfield", '"privacy"'):
                    self.assertNotIn(text, out)

    def test_the_flag_beats_the_environment(self):
        self.assertNotIn("555-0142", self.out("checkpoint", "claude_code", "--privacy", "on", HCP_PRIVACY="off"))
        self.assertIn("555-0142", self.out("checkpoint", "claude_code", "--privacy", "off", HCP_PRIVACY="on"))

    def test_off_sets_aside_the_list_in_the_environment_but_not_one_on_the_command_line(self):
        self.assertIn("Whitfield", self.out("checkpoint", "claude_code", "--privacy", "off", HCP_NAMES=str(self.list)))
        for env, args in (({}, ["--privacy", "off"]), ({"HCP_PRIVACY": "off"}, [])):
            with self.subTest(env=env, args=args):
                self.assertEqual(self.out("checkpoint", "claude_code", "--names", str(self.list), *args, code=2, **env), "")

    def test_a_bad_value_prints_no_session_text(self):
        self.assertEqual(self.out("checkpoint", "claude_code", HCP_PRIVACY="flase", code=2), "")
        self.assertEqual(self.out("checkpoint", "claude_code", "--privacy", "no", code=2), "")

    def test_the_envelope_says_when_it_was_off(self):
        for budget in ("220", "450", "500"):
            cp = json.loads(self.out("checkpoint", "claude_code", "--privacy", "off", "--max-tokens", budget))
            self.assertEqual((cp["privacy"], errors(cp)), ("off", []))
            self.assertLessEqual(tokens.count_json(cp), int(budget))

    def test_a_consumer_with_privacy_on_cleans_an_envelope_made_with_it_off(self):
        path = self.tmp / "off.json"
        self.out("checkpoint", "claude_code", "--privacy", "off", "--out", str(path))
        cp = json.loads(self.out("checkpoint", str(path), "--privacy", "on"))
        self.assertNotIn("privacy", cp)
        self.assertNotIn("555-0142", json.dumps(cp))
        self.assertEqual(json.loads(self.out("checkpoint", str(path), "--privacy", "off"))["privacy"], "off")

    def test_an_envelope_made_with_privacy_on_is_never_relabelled(self):
        path = self.tmp / "on.json"
        self.out("checkpoint", "claude_code", "--privacy", "on", "--out", str(path))
        self.assertNotIn("privacy", json.loads(self.out("checkpoint", str(path))))


class Secrets(unittest.TestCase):
    def test_every_planted_secret_goes_with_privacy_off(self):
        self.addCleanup(privacy, False)
        privacy(False)
        for rule, text, planted in LEAKS:
            if rule not in PERSONAL:
                with self.subTest(rule=rule, text=text):
                    self.assertNotIn(planted, Scrubber()(text))

    def test_every_planted_detail_goes_from_the_calls_after_the_last_message(self):
        from hcp import envelope
        from hcp.model import Event, Ref, Session
        self.addCleanup(privacy, False)
        for on in (False, True):
            privacy(on)
            for rule, text, planted in LEAKS:
                if rule in PERSONAL and not on:
                    continue
                for call in (Event("call", text, True, "", "Bash"), Event("call", "x", False, "Error: " + text, "Bash"), Event("call", "x", False, text, "Bash"),
                             Event("call", "x", True, text, "Bash"), Event("call", "x", None, "line\n" * 40 + text, "Bash")):
                    cp = envelope.build(Session(Ref("codex", "s", "", "", 0.0), events=[Event("user", "go"), call]), "/")
                    self.assertTrue(cp["after_last_message"])
                    self.assertNotIn(planted, json.dumps(cp, ensure_ascii=False), (rule, text, call))

    def test_an_address_after_a_label_is_not_a_password(self):
        self.addCleanup(privacy, False)
        privacy(False)
        for text in ("mailto:dana@example.com", "email:dana@example.com", "Email: dana@example.com", "notes.md:12:dana@example.com",
                     "origin:git@github.com:me/app.git", "npm:react@18.2.0", "cc:dana@example.com",
                     "12:dana@example.com", "http://localhost:3000/users/dana@example.com", "localhost:3000/users/dana@example.com",
                     "GET /users/dana@example.com", "the password reset goes to dana@example.com", "password: ask dana@example.com",
                     "https://dana@bitbucket.org/team/app", "tokens: call 303-555-0142"):
            with self.subTest(text=text):
                self.assertEqual(Scrubber()(text), text)


if __name__ == "__main__":
    unittest.main()
