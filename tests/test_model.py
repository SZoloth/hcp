import unittest

from hcp.model import Collector, Event, Signals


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


if __name__ == "__main__":
    unittest.main()
