import unittest

from hcp.model import LEFT_OUT, SAFE_ID, SCRUB_CHARS, TAIL_CHARS, Collector, Event, Signals, assistant_event, fold, safe_id


class CollectorWindow(unittest.TestCase):
    def test_keeps_newest_per_kind_in_chronological_order(self):
        c = Collector({"user": 2, "command": 1})
        for ev in (Event("command", "c3"), Event("user", "u3"), Event("command", "c2"), Event("user", "u2")):
            c.add(ev)
        self.assertEqual([e.text for e in c.events()], ["u2", "u3", "c3"])

    def test_window_closes_when_user_and_assistant_are_saturated(self):
        c = Collector({"user": 1, "assistant": 1, "command": 50})
        c.add(Event("assistant", "a"))
        self.assertFalse(c.full())
        c.add(Event("user", "u"))
        self.assertTrue(c.full())

    def test_window_closes_when_a_message_is_left_out(self):
        c = Collector({"user": 1, "assistant": 5, "command": 50})
        c.add(Event("user", "newest"))
        self.assertFalse(c.full())
        c.add(Event("user", "older"))
        self.assertTrue(c.full())

    def test_the_kept_conversation_has_no_gap(self):
        c = Collector({"user": 2, "assistant": 9, "command": 9})
        for ev in (Event("user", "u3"), Event("assistant", "a2"), Event("user", "u2"), Event("user", "u1"), Event("command", "c"), Event("assistant", "a1")):
            c.add(ev)
        self.assertEqual([e.text for e in c.events()], ["c", "u2", "a2", "u3"])   # u1 did not fit, so a1 is not taken either

    def test_window_closes_on_enough_text(self):
        c = Collector()
        c.add(Event("assistant", "a" * (TAIL_CHARS - 1)))
        self.assertFalse(c.full())
        c.add(Event("user", "b" * SCRUB_CHARS))
        self.assertTrue(c.full())
        c.add(Event("assistant", "too old"))
        self.assertEqual(c.events()[0].text, "b" * SCRUB_CHARS)   # whole: only the scrubber may see it before a cut

    def test_a_message_too_long_to_scrub_is_left_out_in_one_line(self):
        c = Collector()
        c.add(Event("user", "b" * (SCRUB_CHARS + 1)))
        self.assertFalse(c.full())
        self.assertEqual(c.events()[0].text, LEFT_OUT % (SCRUB_CHARS + 1))

    def test_signals_only_is_full_at_once(self):
        self.assertTrue(Collector({}).full())


class Levels(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(Signals().level(), "unknown")
        self.assertEqual(Signals(context_tokens=10, context_window=100).level(), "ok")
        self.assertEqual(Signals(context_tokens=80, context_window=100).level(), "warn")
        self.assertEqual(Signals(context_tokens=10, context_window=100, quota_used_pct=95).level(), "critical")
        self.assertEqual(Signals(rate_limited=True).level(), "rate_limited")
        self.assertEqual(Signals(context_tokens=150, context_window=100).headroom_tokens, 0)


class SafeId(unittest.TestCase):
    def test_real_id_formats_pass(self):
        for sid in ("0199aaaa-0000-7000-8000-000000000001", "11111111-1111-4111-8111-111111111111",
                    "ses_44444444444444444444444444", "s1", "abcd1234-0000-4000-8000-000000000001",
                    "session-2026-01-05T10-00-abcd1234", "a.b_c:d-e", "x" * 128):
            self.assertTrue(safe_id(sid), sid)

    def test_ids_that_could_inject_an_option_or_a_path_fail(self):
        for sid in ("", "-x", "--dangerously-skip-permissions", ".hidden", "..", "../x", "a/b", "a\\b", "a b", "a;b",
                    "x" * 129, "x" * 1204, "ok\n", "\nok", "ok\x00", "é", None, 5, ["a"]):
            self.assertFalse(safe_id(sid), repr(sid))

    def test_pattern_does_not_accept_a_trailing_newline(self):
        self.assertIsNone(SAFE_ID.match("abc\n"))


class Fold(unittest.TestCase):
    def test_collapses_whitespace(self):
        self.assertEqual(fold("  a \t b\n\n c  "), "a b c")
        self.assertEqual(fold(None), "")

    def test_strips_c0_and_c1_controls(self):
        for c in list(range(0x00, 0x09)) + list(range(0x0e, 0x1c)) + [0x7f] + list(range(0x80, 0x85)) + list(range(0x86, 0xa0)):
            self.assertEqual(fold("a%sb" % chr(c)), "ab", hex(c))
        self.assertEqual(fold("evil \x1b]52;c;ZWNobw==\x07 \x1b[2Jclear"), "evil ]52;c;ZWNobw== [2Jclear")
        self.assertEqual(fold("a\x1fb\x85c"), "a b c")

    def test_truncates_with_an_ellipsis_to_the_limit(self):
        self.assertEqual(fold("y" * 1000, 280), "y" * 279 + "…")
        self.assertEqual(fold("short", 280), "short")
        self.assertEqual(fold("a" * 10, 10), "a" * 10)

    def test_cut_backs_up_to_a_word_boundary_in_the_last_40_percent(self):
        text = "word " * 20
        out = fold(text, 33)
        self.assertEqual(out, "word word word word word word…")
        self.assertLessEqual(len(out), 33)

    def test_a_secret_is_never_cut_to_a_partial_token(self):
        secret = "ghp_" + "Z9" * 18
        text = "x" * 59 + " " + secret + " and then more words"
        out = fold(text, 80)
        self.assertEqual(out, "x" * 59 + "…")
        self.assertNotIn("ghp_", out)

    def test_cut_through_a_long_unbroken_token_still_cuts(self):
        self.assertEqual(fold("aaa " + "b" * 100, 20), "aaa " + "b" * 15 + "…")

    def test_no_backup_when_the_cut_already_lands_on_a_boundary(self):
        self.assertEqual(fold("abcdefghi jklmnopqrs", 11), "abcdefghi…")


class CollectorStripsControls(unittest.TestCase):
    def test_event_text_and_detail_lose_controls(self):
        c = Collector({"edit": 2, "command": 2})
        c.add(Event("edit", "/tmp/\x1b[31mred\x07.py"))
        c.add(Event("command", "ls", False, "bad\x1b[2J"))
        c.add(Event("edit", "\x1b"))
        got = c.events()
        self.assertEqual([(e.kind, e.text, e.detail) for e in got], [("command", "ls", "bad[2J"),
                                                                      ("edit", "/tmp/[31mred.py", "")])


class AssistantEvent(unittest.TestCase):
    def test_a_reply_is_kept_word_for_word_on_one_line(self):
        self.assertEqual(assistant_event("First.\n\n- middle   line\n" * 100).text, " ".join(["First. - middle line"] * 100))


if __name__ == "__main__":
    unittest.main()
