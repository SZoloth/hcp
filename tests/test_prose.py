import unittest

from hcp import prose
from hcp.prose import CHECK, DEAD_END, SUSPECT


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

    def test_a_note_keeps_its_inline_code_and_quotes(self):
        for text in ("I tried `memmap2`, but reverted it because `Cargo.lock` is frozen.",
                     'I tried the "fast. path" flag but it failed.'):
            self.assertEqual(prose.notes(text), [(DEAD_END, text)])

    def test_failure_words_inside_code_or_quotes_still_do_not_count(self):
        for text in ("I tried `git log --grep failed` first.", 'I tried the button labelled "it failed" and it opens.'):
            self.assertEqual(prose.notes(text), [])

    def test_a_verdict_on_something_tried_is_a_dead_end(self):
        for text in (
            "Compiling with `-ffp-contract=off` made no difference, so I dropped the flag.",
            "Re-weighting the classes made it worse (0.69).",
            "Falling back to `backend=bibtex` isn't an option: `biblatex-apa` requires biber.",
            "- **What didn't work:** calling `body.rewind` in a `before_action`.",
        ):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [DEAD_END])

    def test_taking_a_change_back_brings_what_was_tried(self):
        [(kind, note)] = prose.notes("Tried `max.poll.records=50`. Rebalances stop, but throughput falls to 90 msg/s. "
                                     "Not viable, so I restored the old value.")
        self.assertEqual(kind, DEAD_END)
        self.assertTrue(note.startswith("Tried `max.poll.records=50`."), note)
        self.assertEqual(kinds("The lock deadlocks, so that approach is out. I've undone it."), [DEAD_END])

    def test_context_stops_at_the_paragraph(self):
        self.assertEqual(prose.notes("Lint passes.\n\nI've undone the cache change in the worker pool."),
                         [(DEAD_END, "I've undone the cache change in the worker pool.")])

    def test_ordinary_edits_are_not_dead_ends(self):
        for text in ("The file was unused, so I removed it.", "I dropped the table and recreated it.",
                     "I removed the unused import.", "I took the first ticket.",
                     "2:33 PM: go/no-go."):
            with self.subTest(text=text):
                self.assertEqual(prose.notes(text), [])

    def test_an_inch_mark_does_not_open_a_quote(self):
        self.assertEqual(kinds('It breaks at the 27" preset. I tried a wider grid but it failed. Ship it "Friday".'), [DEAD_END])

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

    def test_hedged_causes_are_suspicions(self):
        for text in (
            "My best guess is that `SessionDto` is missing the adapter annotation.",
            "The likely culprit is `_mm_cvtps_epi32`.",
            "I think the January export records `last_login` in UTC.",
            "`track/2` never calls `monitor/1`, which is probably why the messages never arrive.",
            "It looks like cancelled jobs never decrement the counter.",
        ):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [SUSPECT])

    def test_hedged_plans_and_good_news_are_not_suspicions(self):
        for text in ("It looks like the tests pass now.", "I think we should use Redis here.", "This might be worth a refactor.",
                     "The config is probably fine.", "It seems like a good idea."):
            with self.subTest(text=text):
                self.assertEqual(prose.notes(text), [])

    def test_a_conditional_confirmation_resolves_nothing(self):
        note = "I suspect a race in the session cache."
        self.assertFalse(prose.resolves("If the session cache race is confirmed, a lock fixes it.", note))
        self.assertFalse(prose.resolves("The session cache race is not confirmed.", note))

    def test_a_negation_inside_the_suspected_cause_does_not_hide_it(self):
        self.assertEqual(kinds("I suspect the sync wave is wrong, so the job never runs."), [SUSPECT])
        self.assertEqual(kinds("Next I'll check whether the wrapper swallows it, since the error never reaches the caller."),
                         [prose.CHECK])
        self.assertEqual(kinds("If it never starts, I'll check whether the port is taken."), [])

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


class Sections(unittest.TestCase):
    """What an agent lists under a heading or after a label takes its kind from that heading."""

    def test_each_heading_gives_its_items_a_kind(self):
        for heading, kind in (("## Abandoned", DEAD_END), ("### What didn't work", DEAD_END), ("**Rejected approaches**", DEAD_END),
                              ("Things I tried that failed:", DEAD_END), ("Tried and reverted (don't retry):", DEAD_END), ("## Dead ends so far", DEAD_END),
                              ("## Suspicions", SUSPECT), ("Working hypotheses:", SUSPECT), ("Likely culprits:", SUSPECT),
                              ("## Not verified", CHECK), ("Open questions:", CHECK), ("Haven't checked yet:", CHECK), ("## Still unclear", CHECK)):
            with self.subTest(heading=heading):
                self.assertEqual(prose.notes(heading + "\n- the queue adapter, plain text\n- a second item\n\nShipped it."),
                                 [(kind, "the queue adapter, plain text"), (kind, "a second item")])

    def test_a_label_names_the_kind_of_its_line(self):
        self.assertEqual(prose.notes("**Rejected:** a global lock, every request waited"), [(DEAD_END, "a global lock, every request waited")])
        self.assertEqual(prose.notes("Open question: which side closes the socket"), [(CHECK, "which side closes the socket")])

    def test_other_headings_and_settled_items_give_nothing(self):
        for text in ("## Done\n- wrote the adapter", "## Ruled out\n- DNS\n- the proxy", "## Dead ends\n- none", "## Unverified\nNothing",
                     "## Dead ends\n- Node 22 (is fixed now, all tests pass)", "Rejected requests: 401 and 403", "Failed jobs:\n- 12",
                     "## Abandoned\n## Next\n- write docs"):
            with self.subTest(text=text):
                self.assertEqual(prose.notes(text), [])

    def test_a_heading_covers_its_section_and_a_lead_in_only_its_list(self):
        self.assertEqual(kinds("## Abandoned\nThe pool.\nThe cache.\n## Next\nShip."), [DEAD_END, DEAD_END])
        self.assertEqual(kinds("Abandoned:\n- the pool\nShip."), [DEAD_END])


class Phrasing(unittest.TestCase):
    def test_dead_ends_without_the_word_failed(self):
        for text in ("I switched the pool to threads but the import deadlocked.", "Gave up on the streaming parser.",
                     "Dropping the shared cache approach.", "We shouldn't go back to polling.", "Set the flag to 4. No effect.",
                     "I added a debounce to the handler. Took it back out."):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [DEAD_END])

    def test_near_misses(self):
        for text in ("I moved the check but the output is identical.", "I switched to a worker but it hung once, fixed that and all tests pass.",
                     "Dropped the unused import.", "Failed: 0, passed: 12", "Rejected: requests with no token now return 401",
                     "- Hypothesis: added as a dev dependency", "Unknown: the user agent string is blank", "No change to the public API.",
                     "No difference in output between the two versions.", "I switched the queue to Redis, which never times out.",
                     "I replaced the leaky bucket limiter, which leaked memory, with a token bucket.", "Cleaned up the imports and removed them.",
                     "I haven't run into any conflicts.", "We never run migrations in production automatically.", "I'm not sure which name you prefer.",
                     "The color looks off by one pixel, so I adjusted the padding.", "The option is off by default.", "The change is out in version 2.3.",
                     "This fails fast when the config is absent.", "I tried the build again and nothing broke.", "No change needed in the client.", "Reverted commits are listed in the changelog."):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [])

    def test_suspicions_and_checks_in_plain_words(self):
        for text, kind in (("The retry counter nags at me.", SUSPECT), ("I'm not convinced the lock is released.", SUSPECT),
                           ("The proxy may strip the header, not confirmed.", SUSPECT), ("I have not measured memory on real data.", CHECK),
                           ("Unclear whether the index is used.", CHECK), ("The Windows path is still untested.", CHECK)):
            with self.subTest(text=text):
                self.assertEqual(kinds(text), [kind])
        self.assertEqual(kinds("I need to see it fail before I believe it."), [])

    def test_an_identifier_counts_by_its_parts_when_a_suspicion_is_settled(self):
        self.assertTrue(prose.resolves("Fixed: `session_cache` had the race.", "I suspect a race in the session cache."))


class Determinism(unittest.TestCase):
    def test_same_text_same_notes(self):
        text = "I tried X, reverted because Y. I suspect a race in the pool. That approach failed due to Z."
        self.assertEqual(prose.notes(text), prose.notes(text))
        self.assertEqual(kinds(text), [DEAD_END, SUSPECT, DEAD_END])

    def test_notes_are_bounded(self):
        [(_, note)] = prose.notes("I tried " + "very " * 100 + "hard and it failed.")
        self.assertLessEqual(len(note), prose.MAX_NOTE)


if __name__ == "__main__":
    unittest.main()
