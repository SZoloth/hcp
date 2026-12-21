import unittest

from hcp import prose
from hcp.prose import DEAD_END, SUSPECT


def kinds(text):
    return [k for k, _ in prose.notes(text)]


class DeadEnds(unittest.TestCase):
    def test_stated_dead_ends(self):
        for text in (
            "I tried bumping the pool size to 50, reverted because it exhausted file descriptors.",
            "That approach failed due to the ORM caching the stale schema.",
            "We rolled back the migration since it locked the users table for 40s.",
            "Tried pinning urllib3 but the import still fails.",
            "We already tried disabling the cache and it made things worse.",
            "The first fix didn't work: the header is set twice.",
            "Swapping the parser was a dead end.",
        ):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [DEAD_END])

    def test_short_note_borrows_the_sentence_before(self):
        [(kind, note)] = prose.notes("Tried the --no-cache flag. That didn't work.")
        self.assertEqual(kind, DEAD_END)
        self.assertIn("no-cache", note)

    def test_hypothetical_and_reported_text_is_not_a_dead_end(self):
        for text in (
            'The README says "if the build fails, revert the last commit" so be careful.',
            "If the build fails, revert the last commit.",
            "# TODO: this approach failed in v1",
            "What happens if the migration fails?",
            "This approach might fail on Windows.",
            "Make sure you do not revert the lockfile.",
            "The docs mention that the first approach failed for large repos.",
            "```\n# reverted because broken\n```",
            "Run `git revert HEAD` if the deploy failed.",
            "Ran the tests. It passes now.",
            "Never roll back a migration that already ran in production.",
        ):
            with self.subTest(text=text):
                self.assertEqual(prose.notes(text), [])


class Suspicions(unittest.TestCase):
    def test_stated_suspicions(self):
        for text in (
            "I suspect a race condition in the session cache when two requests refresh at once.",
            "My hypothesis is that the token refresh happens after the cookie is written.",
            "I think the bug is in the date parser because it ignores the zone.",
            "It looks like a race between the writer and the compactor.",
        ):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [SUSPECT])

    def test_questions_and_plain_plans_are_not_suspicions(self):
        for text in ("Do you suspect the cache?", "Next, I will update the changelog.", "Fixed: the tests now pass.",
                     "If it times out, check whether the proxy is up."):
            with self.subTest(text=text):
                self.assertEqual(prose.notes(text), [])

    def test_a_check_the_agent_still_owes_is_an_open_question(self):
        self.assertEqual(kinds("Next, I will check whether the retry wrapper swallows the timeout."), [prose.CHECK])

    def test_resolution_needs_a_resolution_word_and_shared_subject(self):
        note = "I suspect a race condition in the session cache."
        self.assertTrue(prose.resolves("Confirmed the session cache race and fixed it with a lock.", note))
        self.assertFalse(prose.resolves("Fixed the typo in the docs.", note))
        self.assertFalse(prose.resolves("The session cache is warm now.", note))


class Determinism(unittest.TestCase):
    def test_same_text_same_notes(self):
        text = "I tried X, reverted because Y. I suspect a race in the pool. That approach failed due to Z."
        self.assertEqual(prose.notes(text), prose.notes(text))
        self.assertEqual(kinds(text), [DEAD_END, SUSPECT, DEAD_END])

    def test_notes_are_bounded(self):
        [(_, note)] = prose.notes("I tried " + "very " * 200 + "hard and it failed.")
        self.assertLessEqual(len(note), prose.MAX_NOTE)


if __name__ == "__main__":
    unittest.main()
